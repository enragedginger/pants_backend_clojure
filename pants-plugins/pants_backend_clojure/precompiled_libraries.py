"""Third-party Clojure libraries, compiled for the JVMs that run tests.

Libraries ship as source, and a JVM that loads one compiles it. A test file runs in a JVM of its
own, so without this it compiles every library it uses, each time it runs.

The libraries of a resolve are compiled together, in two processes:

1. "compile" compiles the library namespaces that first-party code requires, and what those
   require, each into a directory of its own.
2. "check" loads each of them again from its classes, in a fresh JVM. Some libraries compile and
   then do not load. What is left is written out as one JAR for each library JAR.

What stays as source:

- a namespace that does not compile, or does not load from its classes;
- one that the user excludes, and one that first-party code has a file for, among `resources` as well;
- one that needs a namespace or a class that no library of the resolve has;
- one that several JARs have, with files that differ;
- one that defines something a second time, or that another library changes, for a JAR can have only one class of a name;
- one that turns assertions off (a test that has such a library on its classpath is given no classes at all, because
  assertions then stay off for whatever it loads next);
- every namespace that needs one of these. Classes are loaded by the JVM's class loader, and what
  Clojure compiles as it runs by a child of that one: compiled code cannot see a protocol, record
  or type that is still source (https://clojure.atlassian.net/browse/CLJ-1544).

A test is given the classes of a library only if its classpath has that library and every JAR
that the classes were compiled against (see `PrecompiledLibraries.for_classpath`). So the
result of a test depends on no library that the test does not depend on.

The classes come out the same, byte for byte, whatever else was compiled with them. So when a
library changes, or another is used for the first time, the JARs of the others stay as they were,
and with them the cached results of the tests that use only those.
"""

from __future__ import annotations

import json
import logging
import os.path
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePath

from pants.core.target_types import ResourceSourceField
from pants.engine.fs import EMPTY_DIGEST, CreateDigest, Digest, DigestSubset, FileContent, PathGlobs, RemovePrefix
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    execute_process,
    get_digest_contents,
    remove_prefix,
)
from pants.engine.process import FallibleProcessResult
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import AllTargets
from pants.jvm.compile import ClasspathEntry
from pants.jvm.jdk_rules import JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.resolve.coursier_fetch import coursier_fetch_one_coord, get_coursier_lockfile_for_resolve
from pants.jvm.resolve.key import CoursierResolveKey
from pants.source.source_root import SourceRootsRequest, get_optional_source_roots
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

from pants_backend_clojure.config import CLOJURE_SOURCE_EXTENSIONS
from pants_backend_clojure.first_party_namespaces import (
    FirstPartyClojureNamespacesRequest,
    analyze_first_party_clojure_files,
    map_first_party_clojure_namespaces,
)
from pants_backend_clojure.first_party_namespaces import rules as first_party_namespaces_rules
from pants_backend_clojure.jar_entries import JarEntries, JarEntriesRequest, list_jar_entries
from pants_backend_clojure.jar_entries import rules as jar_entries_rules
from pants_backend_clojure.utils.jar_analyzer import namespaces_for_jar_entries
from pants_backend_clojure.utils.namespace_parser import munge_namespace

logger = logging.getLogger(__name__)

# Clojure itself, whose JARs hold its classes. A resolve with nothing else has nothing to compile.
_CLOJURE_ITSELF = {("org.clojure", "clojure"), ("org.clojure", "spec.alpha"), ("org.clojure", "core.specs.alpha")}

# Compiling the libraries of a large application takes half a minute. A library that waits for
# something as it loads would wait for ever.
_TIMEOUT_SECONDS = 15 * 60

_AGENTS = ("-agentlib:", "-agentpath:", "-javaagent:", "-Xrun")

# Three changes to Clojure's compiler, made in copies of its classes that go before them on the
# classpath of the "compile" step, and of no other. With the first two the same code always gives
# the same classes. Both are for the objects that the JVM gives a random hash code. (An option of
# the JVM, `-XX:hashCode`, does so for every object, and so breaks code that tells objects apart by
# `System/identityHashCode`, as a macro can do.)
#
# 1. What a function closes over is put in the order of the hash codes of `LocalBinding` objects.
#    Each now has the number of its local.
# 2. `gen-class` puts methods and fields in the order of maps with classes in their keys. In
#    Clojure's own maps a class now has the hash code of its name. `Util` has two functions for
#    hash codes, and both have to say the same: Clojure fills the cache of a protocol by one and
#    looks in it by the other, and a call that never finds its class there takes 150 times as long.
# 3. Classes are given to the function `precompile/write-class`, and not written to files. The name
#    of a function has the names of all those around it, so that of one within many can be too long
#    for a file, though not for a JAR.
_COMPILER_SCRIPT = "__change_compiler.clj"
_COMPILER_SCRIPT_SOURCE = r"""(require '[clojure.java.io :as io])
(import '(clojure.asm ClassReader ClassVisitor ClassWriter Label MethodVisitor Opcodes))

(defn change [class-name changes-of]
  (let [file (str class-name ".class")
        writer (ClassWriter. ClassWriter/COMPUTE_MAXS)
        out (io/file "changed" file)]
    (with-open [in (io/input-stream (io/resource file))]
      (.accept (ClassReader. in) (changes-of writer) 0))
    (io/make-parents out)
    (with-open [stream (io/output-stream out)]
      (.write stream (.toByteArray writer)))))

(change "clojure/lang/Compiler$LocalBinding"
        (fn [^ClassWriter writer]
          (doto (.visitMethod writer Opcodes/ACC_PUBLIC "hashCode" "()I" nil nil)
            (.visitCode)
            (.visitVarInsn Opcodes/ALOAD 0)
            (.visitFieldInsn Opcodes/GETFIELD "clojure/lang/Compiler$LocalBinding" "idx" "I")
            (.visitInsn Opcodes/IRETURN)
            (.visitMaxs 1 1)
            (.visitEnd))
          writer))

(change "clojure/lang/Util"
        (fn [^ClassWriter writer]
          (proxy [ClassVisitor] [Opcodes/ASM4 writer]
            (visitMethod [access method descriptor signature exceptions]
              (let [^MethodVisitor code (.visitMethod writer access method descriptor signature exceptions)]
                (if (and (#{"hash" "hasheq"} method) (= descriptor "(Ljava/lang/Object;)I"))
                  (proxy [MethodVisitor] [Opcodes/ASM4 code]
                    (visitCode []
                      (let [not-a-class (Label.)]
                        (doto code
                          (.visitCode)
                          (.visitVarInsn Opcodes/ALOAD 0)
                          (.visitTypeInsn Opcodes/INSTANCEOF "java/lang/Class")
                          (.visitJumpInsn Opcodes/IFEQ not-a-class)
                          (.visitVarInsn Opcodes/ALOAD 0)
                          (.visitTypeInsn Opcodes/CHECKCAST "java/lang/Class")
                          (.visitMethodInsn Opcodes/INVOKEVIRTUAL "java/lang/Class" "getName" "()Ljava/lang/String;" false)
                          (.visitMethodInsn Opcodes/INVOKEVIRTUAL "java/lang/String" "hashCode" "()I" false)
                          (.visitInsn Opcodes/IRETURN)
                          (.visitLabel not-a-class)
                          (.visitFrame Opcodes/F_SAME 0 nil 0 nil)))))
                  code))))))

(change "clojure/lang/Compiler"
        (fn [^ClassWriter writer]
          (proxy [ClassVisitor] [Opcodes/ASM4 writer]
            (visitMethod [access method descriptor signature exceptions]
              (let [^MethodVisitor code (.visitMethod writer access method descriptor signature exceptions)]
                (if (= [method descriptor] ["writeClassFile" "(Ljava/lang/String;[B)V"])
                  (do
                    (doto code
                      (.visitCode)
                      (.visitLdcInsn "precompile")
                      (.visitLdcInsn "write-class")
                      (.visitMethodInsn Opcodes/INVOKESTATIC "clojure/lang/RT" "var"
                                        "(Ljava/lang/String;Ljava/lang/String;)Lclojure/lang/Var;" false)
                      (.visitVarInsn Opcodes/ALOAD 0)
                      (.visitVarInsn Opcodes/ALOAD 1)
                      (.visitMethodInsn Opcodes/INVOKEVIRTUAL "clojure/lang/Var" "invoke"
                                        "(Ljava/lang/Object;Ljava/lang/Object;)Ljava/lang/Object;" false)
                      (.visitInsn Opcodes/POP)
                      (.visitInsn Opcodes/RETURN)
                      (.visitMaxs 3 2)
                      (.visitEnd))
                    ;; So that the code that was there is left out.
                    nil)
                  code))))))

(flush)
(System/exit 0)
"""

_SCRIPT = "__precompile.clj"
_SCRIPT_SOURCE = r"""(require '[clojure.java.io :as io] '[clojure.string :as str])
(import '(clojure.asm ClassReader ClassVisitor ClassWriter Opcodes)
        '(java.io File PushbackReader)
        '(java.net URL)
        '(java.util.jar JarEntry JarFile JarOutputStream))

(let [[mode in-dir out-dir] *command-line-args*

      ;; A namespace is known here by its munged name, which is also what its files are named by.
      munged (fn [n] (str/replace (str n) "-" "_"))
      path-of (fn [n] (str/replace n "." "/"))
      resource-of (fn [n suffixes] (some #(io/resource (str (path-of n) %)) suffixes))
      source-of (fn [n] (resource-of n [".clj" ".cljc"]))
      class-of (fn [n] (resource-of n ["__init.class"]))
      jar-of (fn [^URL url] (second (re-find #"([^/]+\.jar)!/" (str url))))
      root-cause (fn [^Throwable thrown] (last (take-while some? (iterate #(.getCause ^Throwable %) thrown))))
      root-message (fn [^Throwable thrown]
                     (let [cause (root-cause thrown)
                           text (str/replace (str cause) #"\p{Cntrl}+" " ")]
                       (subs text 0 (min 300 (count text)))))

      lacks-another? (fn [thrown]
                       (let [causes (take-while some? (iterate #(.getCause ^Throwable %) thrown))]
                         (some #(or (instance? ClassNotFoundException %)
                                    (instance? NoClassDefFoundError %)
                                    (and (instance? java.io.FileNotFoundException %) (str/includes? (str %) "Could not locate")))
                               causes)))

      ;; Of `needs`, a map of namespace -> the namespaces it needs, those that can stay when
      ;; `lost?` cannot: whatever needs one that is lost is lost too.
      surviving (fn [needs lost?]
                  (loop [kept (into (sorted-map) (remove (comp lost? key)) needs)]
                    (let [less (into (sorted-map) (remove (fn [[_ ns]] (some #(or (lost? %) (and (needs %) (not (kept %)))) ns))) kept)]
                      (if (= (count less) (count kept)) (set (keys kept)) (recur less)))))

      ;; The class that `proxy` makes has its methods in the order in which the JVM lists those of
      ;; the class it extends, which is not always the same. This puts them in one that is.
      in-order (fn [^bytes content]
                 (let [reader (ClassReader. content)
                       writer (ClassWriter. 0)
                       methods (atom (sorted-set))]
                   (.accept reader
                            (proxy [ClassVisitor] [Opcodes/ASM4 writer]
                              (visitMethod [_ method descriptor _ _] (swap! methods conj [method descriptor]) nil)
                              (visitEnd []))
                            0)
                   (doseq [wanted @methods]
                     (.accept reader
                              (proxy [ClassVisitor] [Opcodes/ASM4]
                                (visitMethod [access method descriptor signature exceptions]
                                  (when (= wanted [method descriptor])
                                    (.visitMethod writer access method descriptor signature exceptions))))
                              0))
                   (.visitEnd writer)
                   (.toByteArray writer)))

      ;; Always the same bytes for the same classes. The classes are newer than any source, for
      ;; `require` takes the newer of the two.
      write-jar (fn [file entries]
                  (io/make-parents file)
                  (with-open [jar (JarOutputStream. (io/output-stream file))]
                    (doseq [[^String entry content] (into (sorted-map) entries)]
                      (.putNextEntry jar (doto (JarEntry. entry) (.setTimeLocal (java.time.LocalDateTime/of 2099 1 1 0 0))))
                      (.write jar ^bytes content)
                      (.closeEntry jar))))]

  (case mode
    ;; in-dir/wanted: the namespaces to compile, by line. in-dir/source: those to leave as source,
    ;; and patterns for them that end in `.**`.
    ;; out-dir/classes.jar has the classes, out-dir/compiled.edn what there is to know of them.
    "compile"
    (let [lines (fn [file] (remove str/blank? (str/split-lines (slurp (io/file in-dir file)))))
          wanted (map symbol (lines "wanted"))
          [under exactly] ((juxt filter remove) #(str/ends-with? % ".**") (map munged (lines "source")))
          under (map #(subs % 0 (- (count %) 3)) under)
          exactly (set exactly)
          scratch (io/file out-dir "scratch")
          ;; By the directory that each would have been written to, and then by file name.
          written (atom {})
          ;; The directories that got two different classes of one name.
          overwritten (atom #{})
          _ (intern (create-ns 'precompile) 'write-class
                    (fn [class-name ^bytes content]
                      (let [entry (str class-name ".class")
                            ^bytes before (get-in @written [*compile-path* entry])]
                        (when (and before (not (java.util.Arrays/equals before content))) (swap! overwritten conj *compile-path*))
                        (swap! written assoc-in [*compile-path* entry] content))))
          left-as-source? (fn [n] (or (exactly n) (some #(or (= n %) (str/starts-with? n (str % "."))) under)))

          ;; What is known of each namespace that was loaded: the :dir of its classes,
          ;; or :shipped, if its JAR has them already, or :source, why it stays as source; and the
          ;; :needs, other namespaces, and :jars, those its classes were compiled against.
          known (atom {})
          directories (atom 0)
          current (ThreadLocal.)
          note (fn [n k v] (swap! known update-in [n k] (fnil conj #{}) v))
          needs (fn [n] (when-let [by (.get ^ThreadLocal current)] (when (not= n by) (note by :needs n))))

          libs-in (fn libs-in [prefix spec]
                    (let [named #(munged (if prefix (str prefix "." %) %))]
                      (cond (symbol? spec) [(named spec)]
                            (and (sequential? spec) (symbol? (first spec)))
                            (if (or (nil? (second spec)) (keyword? (second spec)))
                              (when-not (some #{:as-alias} spec) [(named (first spec))])
                              (mapcat #(libs-in (first spec) %) (rest spec))))))

          ;; The namespace that a file is loaded for. A file without an `ns` form is part of the
          ;; one that loads it.
          declares-ns? (memoize (fn [^URL source]
                                  (try (with-open [reader (PushbackReader. (io/reader source))]
                                         (binding [*read-eval* false, *default-data-reader-fn* (fn [_ value] value)]
                                           (loop []
                                             (let [form (read {:read-cond :allow :features #{:clj} :eof nil} reader)]
                                               (cond (nil? form) false
                                                     (and (seq? form) (= 'ns (first form))) true
                                                     :else (recur))))))
                                       (catch Throwable _ false))))
          shipped? (fn [n]
                     (when-let [classes (class-of n)]
                       (let [source (source-of n)]
                         (or (nil? source)
                             (> (clojure.lang.RT/lastModified classes (str (path-of n) "__init.class"))
                                (clojure.lang.RT/lastModified source (str/replace (str source) #".*!/" "")))))))
          ;; Which of several is loaded is for the classpath of a test to say, and that is not this
          ;; one. In one JAR it is the `.clj` before the `.cljc`.
          unlike? (fn [n]
                    (let [all-of (fn [suffix] (enumeration-seq (.getResources (clojure.lang.RT/baseLoader) (str (path-of n) suffix))))
                          found (mapcat all-of [".clj" ".cljc"])
                          by-jar (map (comp first val) (group-by jar-of found))]
                      (and (next by-jar) (< 1 (count (distinct (map slurp by-jar)))))))

          ;; Clojure numbers functions, and the names that `gensym` makes, with one counter for all
          ;; namespaces. Here each namespace has a range of its own, which its name decides, so that
          ;; its classes are the same whatever was compiled before. Two that come to the same range
          ;; do not share it, for no two may make the same name: the second has the next that is free.
          ^java.util.concurrent.atomic.AtomicInteger counter
          (try (.get (doto (.getDeclaredField clojure.lang.RT "id") (.setAccessible true)) nil) (catch Throwable _ nil))
          range-size 10000
          ranges 200000
          first-of (fn [r] (* range-size (+ 1000 r)))
          taken (atom #{})
          take-range (fn [n]
                       (locking taken
                         (let [r (first (remove @taken (map #(mod (+ (hash n) %) ranges) (range ranges))))]
                           (swap! taken conj r)
                           r)))
          ;; One that makes more names than a range has goes on into those that follow. Whether they
          ;; were free.
          take-overrun (fn [r]
                         (locking taken
                           (let [more (range (inc r) (inc (quot (- (dec (.get counter)) (first-of 0)) range-size)))
                                 free? (not-any? @taken more)]
                             (swap! taken into more)
                             free?)))

          load-file-of clojure.core/load
          ;; A file can turn assertions off, and Clojure then leaves them off for whatever is loaded next.
          ;; What that is depends on the test. So here each namespace begins with them as they are at first, and a
          ;; test that has such a file on its classpath is given no classes.
          assertions? *assert*
          ;; How often one failed, and not which: where many require one that fails, each has to see it.
          failures (atom 0)
          ;; What was thrown -> the namespaces that it kept from loading.
          kept-from-loading (atom {})
          ;; Whether what was thrown says that there is no such namespace as one that failed before. When
          ;; that is required once more, Clojure may not load it again, and what comes next misses it.
          lacks-failed? (fn [^Throwable cause]
                          (let [[_ quoted plain] (re-matches #"namespace '(.+)' not found|No (?:such )?namespace: (\S+)(?: found)?"
                                                             (str (.getMessage cause)))
                                other (or quoted plain)]
                            (boolean (and other (:cause (@known (munged other)))))))
          ;; Whether a namespace failed only for one that it needs, which what was thrown had kept from
          ;; loading before. Those that need each other in a circle are all at fault.
          fault-of-another? (fn [known n]
                              (let [threw (get @kept-from-loading (:cause (known n)) #{})
                                    needed (fn [n] (filter threw (:needs (known n))))
                                    leads-to-n? (fn [other]
                                                  (loop [[at & more] [other], seen #{}]
                                                    (cond (nil? at) false
                                                          (= at n) true
                                                          (seen at) (recur more seen)
                                                          :else (recur (concat (needed at) more) (conj seen at)))))]
                                (boolean (some (complement leads-to-n?) (needed n)))))
          ;; A macro, an inlined function and a constant end up in what is compiled. So if a namespace gets another one from
          ;; elsewhere, whatever was compiled with either is right for some tests only. So too if it gets a function whose
          ;; class has the name of the one before, or a protocol with another interface. Any other function is looked up as the
          ;; code runs, and can be replaced.
          changed (atom #{})
          watch (fn [n]
                  (doseq [^clojure.lang.Var v (some-> (find-ns (symbol (str/replace n "_" "-"))) ns-interns vals)
                          :when (and (var? v) (.hasRoot v))
                          :let [{:keys [macro inline const]} (meta v)
                                protocol (fn [x] (when (map? x) (:on-interface x)))]
                          :when (or const (fn? (.getRawRoot v)) (protocol (.getRawRoot v)))]
                    (add-watch v ::changed
                               (fn [_ _ before after]
                                 (let [by (.get ^ThreadLocal current)
                                       [old new] (map class [before after])]
                                   (when (and (not= by n)
                                              (cond const true
                                                    (protocol before) (not= (protocol before) (protocol after))
                                                    (= old new) false
                                                    :else (or macro inline
                                                              (= (some-> ^Class old .getName) (some-> ^Class new .getName)))))
                                     (swap! changed into (remove nil? [n by]))))))))
          load-one
          (fn [^String path n]
            (let [by (.get ^ThreadLocal current)
                  number (when counter (.get counter))
                  why (cond (left-as-source? n) "excluded"
                            (nil? (some-> (source-of n) jar-of)) "it is not in a JAR"
                            (unlike? n) "several JARs of the resolve have it, and they differ")
                  ;; Loaded once more, with `:reload`. Its code can be other code the second time, and classes are
                  ;; loaded only once, so that no classes do what the source does.
                  again? (some? (:dir (@known n)))
                  fresh? (nil? (find-ns (symbol (str/replace n "_" "-"))))
                  dir (io/file scratch (str (swap! directories inc)))
                  loading (fn [compile?]
                            (let [r (when counter (take-range n))]
                              (when counter (.set counter (first-of r)))
                              (if compile?
                                (do (.mkdirs dir) (binding [*compile-files* true *compile-path* (str dir)] (load-file-of path)))
                                (binding [*compile-files* false] (load-file-of path)))
                              (when (and counter (not (take-overrun r)) compile?)
                                (throw (Exception. "it makes so many names that some may be those of another namespace")))))]
              (needs n)
              (when (and by (not= *assert* assertions?)) (swap! known assoc-in [by :turns-assertions-off] true))
              (push-thread-bindings {#'*assert* assertions?})
              (when-not again? (swap! known assoc n {:order (count @known) :jar (some-> (source-of n) jar-of)}))
              (.set ^ThreadLocal current n)
              (try
                (cond
                  again? (do (swap! known update n assoc :source "it is loaded more than once" :set-aside true) (loading false))
                  ;; Even with classes in its JAR, one to be left as source is no sure ground for others: first-party
                  ;; code may have another version of it.
                  (and (shipped? n) (not (left-as-source? n)))
                  (do (swap! known update n assoc :shipped true :jar (jar-of (class-of n))) (load-file-of path))
                  why (do (swap! known update n assoc :source why :set-aside true) (loading false))
                  :else
                  (let [failures-before @failures]
                    (try
                      (loading true)
                      (swap! known assoc-in [n :dir] dir)
                      (when (not= *assert* assertions?) (swap! known update n assoc :source "it turns assertions off" :set-aside true))
                      (catch Throwable thrown
                        (swap! known assoc-in [n :source] (root-message thrown))
                        ;; What needs a namespace that loads in no way does not load either.
                        (when (or (< failures-before @failures) (lacks-failed? (root-cause thrown))) (throw thrown))
                        (when fresh? (remove-ns (symbol (str/replace n "_" "-"))))
                        (loading false)))))
                (watch n)
                (catch Throwable thrown
                  (swap! failures inc)
                  (let [cause (root-cause thrown)]
                    (swap! known update n #(assoc % :source (or (:source %) (root-message thrown)) :cause cause))
                    (swap! kept-from-loading update cause (fnil conj #{}) n)
                    ;; Not a library that cannot be compiled, but one that lacks another: one that the
                    ;; resolve leaves out, a namespace that first-party code has, or one that failed, which
                    ;; is then the one to name.
                    (when (or (lacks-another? thrown) (lacks-failed? cause)) (swap! known assoc-in [n :set-aside] true)))
                  (throw thrown))
                (finally
                  (when (not= *assert* assertions?) (swap! known assoc-in [n :turns-assertions-off] true))
                  (pop-thread-bindings)
                  (.set ^ThreadLocal current by)
                  (when counter (.set counter number))))))]

      (alter-var-root #'clojure.core/load
                      (fn [_]
                        (fn [& paths]
                          (doseq [^String path paths]
                            (let [here (#'clojure.core/root-directory (ns-name *ns*))
                                  full (subs (if (str/starts-with? path "/") path (str here "/" path)) 1)
                                  n (str/replace full "/" ".")
                                  source (source-of n)
                                  ;; Required by what it requires. Clojure throws, or does nothing if by itself.
                                  loading? (some #{(str "/" full)} @#'clojure.core/*pending-paths*)]
                              (if (and (not loading?) (if source (declares-ns? source) (class-of n)))
                                (load-one path n)
                                (load-file-of path)))))))
      ;; A namespace that is loaded already is not loaded again for the next that requires it.
      (doseq [v [#'clojure.core/require #'clojure.core/use]]
        (alter-var-root v (fn [f] (fn [& specs] (doseq [spec specs, n (libs-in nil spec)] (needs n)) (apply f specs)))))
      (alter-var-root #'clojure.core/requiring-resolve
                      (fn [f] (fn [sym] (when-let [n (namespace sym)] (needs (munged n))) (f sym))))

      (let [printed (java.io.StringWriter.)]
        (binding [*out* printed *err* printed]
          (doseq [n wanted :when (or (source-of (munged n)) (class-of (munged n)))]
            (binding [*assert* assertions?] (try (require n) (catch Throwable _))))))

      ;; What a namespace refers to without having asked for it: names it was given by a macro,
      ;; and the JARs of the Java classes it imports.
      (doseq [[n _] @known, :let [found (find-ns (symbol (str/replace n "_" "-")))] :when found]
        (doseq [other (concat (vals (ns-aliases found)) (map #(.ns ^clojure.lang.Var %) (filter var? (vals (ns-refers found)))))
                :let [other (munged (ns-name other))] :when (not= other n)]
          (note n :needs other))
        (doseq [^Class c (vals (ns-imports found))
                :let [from (some-> c .getProtectionDomain .getCodeSource .getLocation str)
                      jar (when from (second (re-find #"([^/]+\.jar)(?:!/)?$" from)))]
                :when jar]
          (note n :jars jar)))

      ;; The class of a `defn` is named by its namespace and its name alone. So there are two of one name where a file
      ;; defines a function a second time, or changes one of another namespace, and only one of them can be in a JAR.
      ;; Both namespaces then stay as source, with all that needs them: some of that may have been compiled with what
      ;; was changed, and a test need not have what changed it.
      (let [namespace? (memoize (fn [n] (or (@known n) (source-of n) (class-of n))))
            ;; `a/b$f.class` is of the namespace `a.b`, or else of a type `b` in the namespace `a`.
            owner-of (fn [entry]
                       (let [named (str/replace (re-find #"^[^$]*?(?=\$|__init\.class$|\.class$)" entry) "/" ".")]
                         (if (namespace? named) named (str/replace named #"\.[^.]*$" ""))))
            made-by (reduce (fn [made-by [n entry]] (update made-by entry (fnil conj #{}) n))
                            {}
                            (for [[n {:keys [dir]}] @known :when dir, entry (keys (@written (str dir)))] [n entry]))
            ;; Whether a JAR has the class already, other than that of the one namespace that made it here.
            there? (fn [entry owner by]
                     (when-let [there (io/resource entry)]
                       (or (:shipped (@known owner)) (not= (jar-of there) (:jar (@known (first by)))))))
            twice (concat (filter @known @changed)
                          (for [[n {:keys [dir]}] @known :when (and dir (@overwritten (str dir)))] n)
                          (for [[entry by] made-by
                                :let [owner (owner-of entry)]
                                :when (and (some #(not= owner %) by) (or (next by) (there? entry owner by)))
                                n (conj by owner) :when (@known n)]
                            n))]
        ;; Not one that stays for another reason: that may be one to warn of.
        (doseq [n twice :when (not (:source (@known n)))]
          (swap! known update n assoc :source "it has something that is defined twice" :set-aside true)))

      (let [known @known
            loaded (into #{} (map munged) (loaded-libs))
            stays-source? (fn [n]
                            (if-let [{:keys [source]} (known n)]
                              source
                              ;; Clojure loads its own specs, from source, as it starts, in every
                              ;; JVM. They hold no protocol, record or type to miss.
                              (when (and (loaded n) (not= n "clojure.core.specs.alpha") (source-of n) (not (shipped? n)))
                                "it was loaded, by a `user.clj` say, before libraries were compiled")))
            kept (surviving (into {} (map (fn [[n {:keys [needs]}]] [n (or needs #{})])) known) stays-source?)
            lost? (fn [n] (or (stays-source? n) (and (known n) (not (kept n)))))
            needs-lost (fn [n] (when (lost? n) (some #(when (lost? %) (str "it needs " %)) (sort (:needs (known n))))))
            jar-of-ns (fn [n] (or (:jar (known n)) (some-> (or (class-of n) (source-of n)) jar-of)))
            ;; These are not from Clojure's compiler: a library can write classes of its own.
            files-in (fn [^File dir]
                       (for [^File f (file-seq dir) :when (.isFile f)]
                         [(str/replace (str (.relativize (.toPath dir) (.toPath f))) "\\" "/")
                          (java.nio.file.Files/readAllBytes (.toPath f))]))
            classes (into (sorted-map)
                          (for [[n {:keys [dir]}] known :when (and dir (kept n))]
                            [n (into (sorted-map)
                                     (for [[entry content] (into (@written (str dir) {}) (files-in dir))]
                                       [entry (if (str/includes? entry "/proxy$") (in-order content) content)]))]))]
        (write-jar (io/file out-dir "classes.jar") (apply merge {} (vals classes)))
        (spit (io/file out-dir "compiled.edn")
              (pr-str {:compiled (into (sorted-map)
                                       (for [[n files] classes :let [{:keys [order jar needs jars]} (known n)]]
                                         [n {:order order
                                             :jar jar
                                             :needs (into (sorted-set) (filter classes) needs)
                                             :jars (disj (into (sorted-set) (remove nil?) (concat jars (map jar-of-ns needs))) jar)
                                             :classes (vec (keys files))}]))
                       :failed (into (sorted-map)
                                     (for [[n {:keys [source set-aside]}] known
                                           :when (and source (not set-aside) (not (fault-of-another? known n)))]
                                       [n source]))
                       :assertions-off (into (sorted-set) (keep :jar) (filter :turns-assertions-off (vals known)))
                       ;; Every one that was not compiled, those that are not at fault as well.
                       :not-compiled (into (sorted-map)
                                           (for [n (into (set (keys known)) (mapcat :needs) (vals known))
                                                 :let [why (or (stays-source? n) (needs-lost n))]
                                                 :when why]
                                             [n why]))}))))

    ;; in-dir: what "compile" left, with its classes.jar first on the classpath. out-dir/jars has
    ;; the classes of each JAR in a JAR of the same name; out-dir/precompiled.json says which other
    ;; JARs each needs, and which namespaces had to stay as source.
    "check"
    (let [{:keys [compiled failed not-compiled assertions-off]} (read-string (slurp (io/file in-dir "compiled.edn")))
          printed (java.io.StringWriter.)
          broken (binding [*out* printed *err* printed]
                   (into (sorted-map)
                         ;; In the order in which they were compiled: some load only after another.
                         (for [n (sort-by (comp :order compiled) (keys compiled))
                               :let [problem (try (require (symbol (str/replace n "_" "-")))
                                                  nil
                                                  (catch Throwable thrown (root-message thrown)))]
                               :when problem]
                           [n problem])))
          kept (surviving (into {} (map (fn [[n {:keys [needs]}]] [n needs])) compiled) broken)
          ;; Of those that broke, the ones to name are those that need no other that did.
          roots (into (sorted-map) (remove (fn [[n _]] (some broken (:needs (compiled n))))) broken)
          by-jar (group-by (comp :jar compiled) (sort kept))
          json (fn json [value]
                 (cond (map? value) (str "{" (str/join "," (map (fn [[k v]] (str (json k) ":" (json v))) value)) "}")
                       (coll? value) (str "[" (str/join "," (map json value)) "]")
                       (number? value) (str value)
                       :else (let [text (str/replace (str value) #"\p{Cntrl}+" " ")]
                               (str "\"" (str/replace text #"[\\\"]" #(str "\\" %)) "\""))))]
      (with-open [jar (JarFile. (io/file in-dir "classes.jar"))]
        (doseq [[name namespaces] by-jar]
          (write-jar (io/file out-dir "jars" name)
                     (for [n namespaces, entry (:classes (compiled n))]
                       [entry (.readAllBytes (.getInputStream jar (.getEntry jar entry)))]))))
      (spit (io/file out-dir "precompiled.json")
            (json (sorted-map "namespaces" (count kept)
                              "jars" (into (sorted-map) (for [[name namespaces] by-jar]
                                                          [name (disj (into (sorted-set) (mapcat #(:jars (compiled %))) namespaces)
                                                                      name)]))
                              "assertions_off" assertions-off
                              "failed" (merge failed roots)
                              "from_source" (into not-compiled
                                                  (for [n (keys compiled)
                                                        :when (not (kept n))
                                                        :let [lost (first (remove kept (:needs (compiled n))))]]
                                                    [n (or (broken n) (str "it needs " lost))])))))))
  (flush)
  (System/exit 0))
"""


@dataclass(frozen=True)
class PrecompiledLibrariesRequest:
    """Request for the libraries of a resolve, compiled for tests that run on `jdk`.

    Attributes:
        jvm_options: Options of the JVMs that run the tests. The code of a macro can depend on
            them, on a system property say, so libraries are compiled with the same.
        exclude: Namespaces to leave as source, and patterns for them that end in `.**`.
    """

    resolve: CoursierResolveKey
    jdk: JdkRequest
    jvm_options: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrecompiledLibrary:
    """The classes of one library: a digest that holds one JAR, named as the library's own is."""

    digest: Digest
    # The names of the other JARs that the classes were compiled against.
    needs: tuple[str, ...]


@dataclass(frozen=True)
class PrecompiledLibraries:
    """The libraries of a resolve that are compiled, by the name of the library's JAR."""

    libraries: FrozenDict[str, PrecompiledLibrary]
    # The JARs with a namespace that turns assertions off. They stay off for what a test loads after it.
    turn_assertions_off: tuple[str, ...] = ()

    def for_classpath(self, jars: Iterable[str]) -> dict[str, Digest]:
        """Those that can be used on a classpath with these JARs, by the name of the library's JAR.

        A library is left as source where the classpath lacks something that its classes were
        compiled against, and so is every library that needs it.
        """
        on_classpath = {os.path.basename(jar) for jar in jars}
        if not on_classpath.isdisjoint(self.turn_assertions_off):
            return {}
        usable = {jar for jar in self.libraries if jar in on_classpath}
        while True:
            left_as_source = {
                jar
                for jar in usable
                if not all(needed in usable if needed in self.libraries else needed in on_classpath for needed in self.libraries[jar].needs)
            }
            if not left_as_source:
                return {jar: self.libraries[jar].digest for jar in sorted(usable)}
            usable -= left_as_source


_NOTHING_PRECOMPILED = PrecompiledLibraries(FrozenDict())


@dataclass(frozen=True)
class NamespacesAmongResources:
    """The namespaces, munged, for which there is a Clojure file in a `resources` target, of any resolve."""

    namespaces: tuple[str, ...]


@rule(desc="Find Clojure files among resources", level=LogLevel.DEBUG)
async def find_namespaces_among_resources(all_targets: AllTargets) -> NamespacesAmongResources:
    """`require` finds such a file as it finds a source, by its path from the source root.

    A `resources` target has no resolve, so these are for all of them.
    """
    paths = [os.path.normpath(target[ResourceSourceField].file_path) for target in all_targets if target.has_field(ResourceSourceField)]
    files = [PurePath(path) for path in paths if path.endswith(CLOJURE_SOURCE_EXTENSIONS)]
    # One without a source root is no error here: only what depends on it has to have one.
    roots = await get_optional_source_roots(SourceRootsRequest.for_files([str(file) for file in files]))
    return NamespacesAmongResources(
        tuple(
            sorted(
                {
                    ".".join(file.relative_to(root.source_root.path).with_suffix("").parts)
                    for file, root in roots.path_to_optional_root.items()
                    if root.source_root
                }
            )
        )
    )


def names_to_leave_as_source(exclude: Iterable[str], first_party: Iterable[str], jars: Iterable[JarEntries]) -> tuple[str, ...]:
    """The names in `exclude`, and the namespaces that both first-party code and one of the JARs have.

    Only those, for libraries are compiled again when this changes, and that is not to happen with
    each first-party file that is added.
    """
    in_jars = {namespace for jar in jars for namespace in namespaces_for_jar_entries(jar.entries)}
    return tuple(sorted({*exclude, *(namespace for namespace in first_party if munge_namespace(namespace) in in_jars)}))


def _lines(names: Iterable[str]) -> bytes:
    return "".join(f"{name}\n" for name in sorted(set(names))).encode()


def _process_failed_message(resolve: str, step: str, result: FallibleProcessResult) -> str:
    output = "\n".join(part.decode(errors="replace").strip() for part in (result.stdout, result.stderr)).strip()
    return (
        f"The Clojure libraries of the resolve `{resolve}` could not be precompiled (to {step} them ended with exit code "
        f"{result.exit_code}), so tests load them from source, which is slower. A library may do something as it is loaded that "
        "stops the JVM or never ends: name its namespaces in `[clojure-test-runner].precompile_exclude`. Or an option in "
        "`[clojure-test-runner].jvm_options` may work only where tests run, such as one that names a file. To do without "
        f"precompiled libraries, set `[clojure-test-runner].precompile_libraries = false`.\n\n{output[-2000:]}"
    )


def _fetch_failed_message(resolve: str, error: Exception) -> str:
    return (
        f"The Clojure libraries of the resolve `{resolve}` could not be precompiled, so tests load them from source, which is "
        "slower. To compile them takes every JAR of the lockfile, and one could not be fetched. To do without precompiled "
        f"libraries, set `[clojure-test-runner].precompile_libraries = false`.\n\n{str(error)[-2000:]}"
    )


def _failed_namespaces_message(resolve: str, failed: Mapping[str, str]) -> str:
    shown = "\n".join(f"  {namespace}: {why}" for namespace, why in list(failed.items())[:10])
    more = f"\n  and {len(failed) - 10} more" if len(failed) > 10 else ""
    one = len(failed) == 1
    return (
        f"{len(failed)} library namespace{'' if one else 's'} of the resolve `{resolve}` cannot be precompiled. Tests load "
        f"{'it' if one else 'them'} from source, with every library namespace that requires {'it' if one else 'one of them'}, "
        f"as they would without precompiling:\n\n{shown}{more}\n\n"
        "To say that this is expected, name them in `[clojure-test-runner].precompile_exclude`. A pattern such as "
        "`some.library.**` takes in all namespaces under a name."
    )


@rule(desc="Precompile Clojure libraries", level=LogLevel.DEBUG)
async def precompile_libraries(request: PrecompiledLibrariesRequest) -> PrecompiledLibraries:
    resolve = request.resolve.name
    first_party_request = FirstPartyClojureNamespacesRequest(resolve)
    lockfile, first_party_files, first_party, among_resources = await concurrently(
        get_coursier_lockfile_for_resolve(request.resolve),
        analyze_first_party_clojure_files(first_party_request, **implicitly()),
        map_first_party_clojure_namespaces(first_party_request, **implicitly()),
        find_namespaces_among_resources(**implicitly()),
    )
    if all((entry.coord.group, entry.coord.artifact) in _CLOJURE_ITSELF for entry in lockfile.entries):
        return _NOTHING_PRECOMPILED
    wanted = {namespace for required in first_party_files.analysis.requires.values() for namespace in required}
    wanted -= first_party.mapping.keys()
    if not wanted:
        return _NOTHING_PRECOMPILED

    # Clojure first: a library can come with an old copy of a namespace of Clojure's own, and the
    # first on the classpath is the one that is loaded.
    entries = sorted(lockfile.entries, key=lambda entry: (entry.coord.group, entry.coord.artifact) not in _CLOJURE_ITSELF)
    try:
        library_entries = await concurrently(coursier_fetch_one_coord(entry, **implicitly()) for entry in entries)
    except Exception as e:
        # A test needs only the JARs it depends on, and may well have them.
        logger.warning(_fetch_failed_message(resolve, e))
        return _NOTHING_PRECOMPILED
    jar_entries = await concurrently(
        list_jar_entries(JarEntriesRequest(entry.digest, entry.filenames[0]), **implicitly()) for entry in library_entries
    )
    first_party_names = (*first_party.mapping, *among_resources.namespaces)
    jdk, script = await concurrently(
        prepare_jdk_environment(**implicitly({request.jdk: JdkRequest})),
        create_digest(
            CreateDigest(
                [
                    FileContent(_SCRIPT, _SCRIPT_SOURCE.encode()),
                    FileContent("requested/wanted", _lines(wanted)),
                    FileContent("requested/source", _lines(names_to_leave_as_source(request.exclude, first_party_names, jar_entries))),
                ]
            )
        ),
    )
    libraries = dict(ClasspathEntry.immutable_inputs(library_entries, prefix="__libraries"))
    library_jars = tuple(ClasspathEntry.immutable_inputs_args(library_entries, prefix="__libraries"))
    # A library that draws would otherwise open a window, or fail where there is no display.
    # And one that waits for a debugger would wait for ever. No other agent is loaded either: its
    # file may be one that only the tests are given.
    jvm_options = (
        "-Djava.awt.headless=true",
        *(option for option in request.jvm_options if not option.startswith(_AGENTS)),
    )
    # With every JAR, for the one that has Clojure's compiler can be a fork with a name of its own.
    changing = JvmProcess(
        jdk=jdk,
        argv=["clojure.main", _COMPILER_SCRIPT],
        classpath_entries=library_jars,
        input_digest=await create_digest(CreateDigest([FileContent(_COMPILER_SCRIPT, _COMPILER_SCRIPT_SOURCE.encode())])),
        extra_immutable_input_digests=libraries,
        extra_jvm_options=jvm_options,
        description="Prepare Clojure's compiler to compile libraries",
        output_directories=("changed",),
        level=LogLevel.DEBUG,
        timeout_seconds=_TIMEOUT_SECONDS,
        use_nailgun=False,
    )
    compiler = await execute_process(await jvm_process(**implicitly({changing: JvmProcess})), **implicitly())
    if compiler.exit_code != 0:
        logger.warning(_process_failed_message(resolve, "prepare to compile", compiler))
        return _NOTHING_PRECOMPILED

    def step(name: str, argv: tuple[str, ...], digest: Digest, **kwargs) -> JvmProcess:
        return JvmProcess(
            jdk=jdk,
            argv=["clojure.main", _SCRIPT, name, *argv],
            input_digest=digest,
            extra_immutable_input_digests={**libraries, **kwargs.pop("inputs", {})},
            description=f"Precompile the Clojure libraries of the resolve `{resolve}` ({name})",
            level=LogLevel.INFO,
            timeout_seconds=_TIMEOUT_SECONDS,
            use_nailgun=False,
            **kwargs,
        )

    compiling = step(
        "compile",
        ("requested", "compiled"),
        script,
        classpath_entries=("__compiler/changed", *library_jars),
        inputs={"__compiler": compiler.output_digest},
        extra_jvm_options=jvm_options,
        output_files=("compiled/classes.jar", "compiled/compiled.edn"),
    )
    compiled = await execute_process(await jvm_process(**implicitly({compiling: JvmProcess})), **implicitly())
    if compiled.exit_code != 0:
        logger.warning(_process_failed_message(resolve, "compile", compiled))
        return _NOTHING_PRECOMPILED

    checking = step(
        "check",
        ("__compiled/compiled", "checked"),
        script,
        classpath_entries=("__compiled/compiled/classes.jar", *library_jars),
        inputs={"__compiled": compiled.output_digest},
        extra_jvm_options=jvm_options,
        output_directories=("checked/jars",),
        output_files=("checked/precompiled.json",),
    )
    checked = await execute_process(await jvm_process(**implicitly({checking: JvmProcess})), **implicitly())
    if checked.exit_code != 0:
        logger.warning(_process_failed_message(resolve, "load", checked))
        return _NOTHING_PRECOMPILED

    [report_file] = await get_digest_contents(
        await digest_subset_to_digest(DigestSubset(checked.output_digest, PathGlobs(["checked/precompiled.json"])))
    )
    report = json.loads(report_file.content)
    if report["failed"]:
        logger.warning(_failed_namespaces_message(resolve, report["failed"]))
    from_source = "".join(f"\n  {namespace}: {why}" for namespace, why in report["from_source"].items())
    logger.debug(
        f"{report['namespaces']} library namespaces of the resolve `{resolve}` are precompiled, and "
        f"{len(report['from_source'])} are loaded from source{':' if from_source else '.'}{from_source}"
    )

    jars = await remove_prefix(RemovePrefix(checked.output_digest, "checked")) if report["jars"] else EMPTY_DIGEST
    digests = await concurrently(digest_subset_to_digest(DigestSubset(jars, PathGlobs([f"jars/{jar}"]))) for jar in report["jars"])
    digests = await concurrently(remove_prefix(RemovePrefix(digest, "jars")) for digest in digests)
    return PrecompiledLibraries(
        FrozenDict(
            {jar: PrecompiledLibrary(digest, tuple(needs)) for (jar, needs), digest in zip(report["jars"].items(), digests, strict=True)}
        ),
        tuple(report["assertions_off"]),
    )


def rules():
    return [*collect_rules(), *first_party_namespaces_rules(), *jar_entries_rules()]
