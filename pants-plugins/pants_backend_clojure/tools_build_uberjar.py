"""Build uberjars using Clojure tools.build.

This module provides the rule that builds a deploy jar with tools.build, the official Clojure
build library: compiled ahead of time, or source-only (nothing compiled).

Pants/Coursier already resolves all dependencies, so tools.deps is not used for that. We:
1. Lay out compile-time JARs in one directory (includes provided deps)
2. Lay out runtime JARs in another directory: those of the classpath of what the jar keeps
3. Tell tools.build which of those JARs go into the jar (a provided JAR that kept code
   depends on is on that classpath too, and is left out by name) and in what order: see
   `jars_in_precedence_order`
"""

from __future__ import annotations

import json
import logging
import signal
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from pants.engine.fs import EMPTY_DIGEST, AddPrefix, CreateDigest, Digest, Directory, FileContent, MergeDigests, RemovePrefix
from pants.engine.intrinsics import add_prefix, create_digest, execute_process, merge_digests, remove_prefix
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.jvm.classpath import Classpath
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.target_types import JvmJdkField
from pants.util.logging import LogLevel

from pants_backend_clojure.subsystems.tools_build import ToolsBuildClasspathRequest, ToolsBuildSubsystem, get_tools_build_classpath
from pants_backend_clojure.utils.namespace_parser import munge_namespace

logger = logging.getLogger(__name__)


def jars_in_precedence_order(
    classpath_filenames: Iterable[str], third_party_jars: Collection[str], jar_order: Iterable[str] = ()
) -> tuple[str, ...]:
    """The JARs of a classpath in the order in which a deploy jar takes files from them.

    When several JARs have a file at one path, the jar gets the copy of the JAR that comes
    first here (files that are merged, such as service registrations, aside). The order is:

    1. JARs built from this repository's own targets (resources, compiled Java and the like),
    2. then third-party JARs: those named in `third_party_jars`, the lockfile's file names,

    and within each of the two, the order of `jar_order`. So a file of yours always beats a
    library's, and between libraries the winner is the same on every machine.

    `classpath_filenames` is `Classpath.args()`, and says which JARs there are. It also names
    loose files (Clojure sources), which are not JARs and are left out, and may name a JAR more
    than once. Its own order is not used when `jar_order` knows better: for a classpath asked
    for with many roots, as a deploy jar's is, it is not the order any other goal would see.
    A JAR that `jar_order` does not name comes after those it does.
    """
    rank = {name: index for index, name in enumerate(dict.fromkeys(jar_order))}
    jars = [name for name in dict.fromkeys(classpath_filenames) if name.endswith(".jar")]
    jars.sort(key=lambda name: rank.get(name, len(rank)))  # A stable sort: the rest keep their order.
    return (
        *(jar for jar in jars if jar not in third_party_jars),
        *(jar for jar in jars if jar in third_party_jars),
    )


# The namespaces to compile besides the main one, for the build script and the JVM that compiles.
# They are in a file and not in the code: thousands of them would be more than the JVM allows a
# method or a string to have.
_AOT_NAMESPACES_FILE = "aot-namespaces.edn"
# A namespace that requires them, and is compiled after the main one. To name them all to
# `compile` would load each again that is loaded already, which defines its protocols and records
# anew under those that were compiled against them. `require` loads what is not loaded yet, and
# what is loaded while `compile` runs is compiled.
_AOT_ENTRY_DIRECTORY = "aot-entry"
_AOT_ENTRY = "pants-aot-entry"
_AOT_ENTRY_SOURCE = f'''\
(ns {_AOT_ENTRY})

(doseq [namespace (read-string (slurp "{_AOT_NAMESPACES_FILE}"))]
  (require namespace)
  (when-not (find-ns namespace)
    (throw (ex-info (str "`aot_namespaces` names `" namespace "`, and the file that has it declares another namespace. "
                         "Name it as the file does, with a dash where that has one.")
                    {{}}))))
'''

# Lines the build script prints for the rule to pass on: a message for the user, as a Clojure
# string on the rest of the line. A warning is logged as one. An error is why the build stopped,
# and is the whole of what the user is told.
SCRIPT_WARNING = "PANTS-CLOJURE-WARNING: "
SCRIPT_ERROR = "PANTS-CLOJURE-ERROR: "


def script_messages(stdout: str, marker: str) -> list[str]:
    """The messages that the build script printed after `marker`, one per line of `stdout`."""
    messages = []
    for line in stdout.split("\n"):  # Not splitlines: a message may hold other line separators.
        if line.startswith(marker):
            text = line[len(marker) :]
            try:
                # What `pr-str` writes for a string reads as JSON: quotes, backslashes and
                # newlines escaped the same way.
                message = json.loads(text, strict=False)
            except ValueError:
                message = text
            messages.append(message if isinstance(message, str) else text)
    return messages


def generate_build_script(
    main_ns: str,
    java_cmd: str,
    provided_namespaces: tuple[str, ...] = (),
    provided_jar_namespaces: tuple[str, ...] = (),
    class_dir: str = "classes",
    uber_file: str = "app.jar",
    aot: bool = True,
    compile_jars: tuple[str, ...] = (),
    uber_jars: tuple[str, ...] = (),
    own_jars_count: int = 0,
    direct_linking: bool = False,
    compile_jvm_options: tuple[str, ...] = (),
    reproducible: bool = False,
    manifest: tuple[tuple[str, str], ...] = (),
) -> str:
    """Generate a tools.build script that uses Pants-provided classpaths.

    This script:
    1. Compiles with `compile_jars` on the classpath (all deps including provided), unless `aot` is off
    2. Packages `uber_jars`: exactly those, chosen by the caller
    3. Compiles the main namespace and those of `aot-namespaces.edn`, if there is one. Clojure
       compiles what they require along with them
    4. Finds the class to start from the main namespace's `:gen-class`, read with Clojure's
       reader, and checks that it can be started (see "The main class" in the script)
    5. No tools.deps resolution needed - Pants already resolved everything

    The script is self-contained and only depends on tools.build being on the classpath.

    Args:
        main_ns: The main namespace to compile (e.g., my.app.core)
        java_cmd: Path to the Java executable (tools.build forks a subprocess for AOT)
        provided_namespaces: Namespaces whose classes are left out of the final JAR, by name
            (e.g., ("api.interface",)). Dashes or underscores, either is taken.
        provided_jar_namespaces: Namespaces found in the JARs that are left out. The classes of
            one of these are left out too, unless something the jar keeps provides it as well.
        aot: Whether to compile. Without it the jar holds the sources and the dependencies'
            JARs and nothing compiled here: a source-only jar, started through `clojure.main`.
        compile_jars: Paths of the JARs to compile against, in classpath order.
        uber_jars: Paths of the JARs whose contents go into the jar (those that `provided`
            leaves out are not among them), in order of precedence:
            of a file that several have, the first one's copy is kept. The application's own
            sources and compiled classes come before all of them.
        own_jars_count: How many of `uber_jars`, from the first, are built from this repository.
        direct_linking: Whether to compile with Clojure's `:direct-linking`. It holds for every
            namespace the compile reaches, not the main one alone.
        compile_jvm_options: JVM options for the JVM that tools.build starts to compile in. That
            JVM is not this script's, and inherits none of its options.
        reproducible: Whether to write the jar with sorted entries and fixed times.
        manifest: Attributes for the jar's manifest, as names and values.
        class_dir: Directory for compiled classes
        uber_file: Output uberjar filename

    Everything put into the script from outside goes in as a string literal, written by
    `json.dumps`: a namespace or a file name is never spliced in as code.
    """
    # The provided namespaces go into the script by name. Which class files belong to them is
    # worked out there, after compilation, from what the compiler wrote: a pattern on the
    # namespace's path cannot tell `a.b` from `a.b-c` or `a.b.c`.
    provided_namespaces_vec = " ".join(json.dumps(ns) for ns in provided_namespaces)
    provided_jar_namespaces_vec = " ".join(json.dumps(ns) for ns in provided_jar_namespaces)
    # A source-only jar says what it is in its manifest. A compiled one has tools.build's own.
    # What was asked for replaces either.
    own_manifest = {} if aot else {"Created-By": "Pants Build System", "X-Source-Only": "true"}
    extra_manifest = " ".join(f"{json.dumps(name)} {json.dumps(value)}" for name, value in {**own_manifest, **dict(manifest)}.items())

    compile_opts = "{:direct-linking true}" if direct_linking else "nil"

    compile_jvm_options_vec = " ".join(json.dumps(option) for option in compile_jvm_options)
    compile_jars_vec = " ".join(json.dumps(jar) for jar in compile_jars)
    uber_jars_vec = " ".join(json.dumps(jar) for jar in uber_jars)

    # Use double braces to escape braces in the f-string
    return f'''
(ns build
  (:require [clojure.tools.build.api :as b]
            [clojure.java.io :as io]
            [clojure.pprint :as pprint]
            [clojure.string :as str]))

(def class-dir {json.dumps(class_dir)})
(def uber-file {json.dumps(uber_file)})
(def main-ns (symbol {json.dumps(main_ns)}))
(def java-cmd {json.dumps(java_cmd)})
;; For the JVM that compile-clj starts. It is a JVM of its own: what this one was started
;; with does not reach it.
(def compile-java-opts [{compile_jvm_options_vec}])
(def provided-namespaces [{provided_namespaces_vec}])
(def provided-jar-namespaces [{provided_jar_namespaces_vec}])
(def aot? {"true" if aot else "false"})
(def reproducible? {"true" if reproducible else "false"})
;; Namespaces to compile besides the main one and what that requires.
(def aot-namespaces
  (let [file (io/file "{_AOT_NAMESPACES_FILE}")]
    (when (.isFile file)
      (read-string (slurp file)))))
;; What compile-clj binds *compiler-options* to around the compile, in the JVM it starts. The
;; binding is in force for everything that compile loads, so for the namespaces the main one
;; requires as well. nil is the compiler's own defaults.
(def compile-opts {compile_opts})
(def extra-manifest {{{extra_manifest}}})
;; The JARs, in the order Pants worked out: its own before third-party ones, and within each
;; the order of the classpath. Nothing below lists a directory to find them: a directory
;; listing comes in whatever order the file system likes.
(def compile-jars [{compile_jars_vec}])
(def uber-jars [{uber_jars_vec}])
;; Those of them that are not libraries: they come first.
(def own-jars (set (take {own_jars_count} uber-jars)))
;; `uber` insists on a :class-dir and decides for itself where its files rank. It is given a
;; directory that does not exist; the real one leads the paths in `uber-libs`.
(def no-class-dir "no-classes")

;; ---------------------------------------------------------------------------
;; Leaving the classes of provided namespaces out
;;
;; Compiling the main namespace compiles everything it loads, provided namespaces
;; included, into the class directory. Their classes are deleted again before the
;; jar is made. Which classes are theirs is decided by attribution: every class
;; file is given to the namespace it belongs to, and goes if that namespace is
;; provided.
;;
;; The compiler writes these for a namespace, and names them in more than one way:
;;   a/b_c__init.class        the loader: the resource path (`-` to `_`, `.` to `/`)
;;   a/b_c$f.class            fns, reify: the name munged (`?` to `_QMARK_`, ...)
;;   a/b_c/Rec.class          records, types, protocols, interfaces: a directory
;;   a/b_c/proxy$...          proxies: directories under that one
;;   a/b_c.class              :gen-class without :name
;; The namespaces present are those with a loader class. A class file belongs to
;; the namespace with the longest path it starts with, where what follows is
;; `__init.class`, `$`, `/` or `.class`. So `a/b_c$f.class` is not `a.b`'s, and
;; `a/b/c$f.class` is `a.b.c`'s where that namespace exists.
;;
;; A class named by `:gen-class :name`, `gen-class` or `gen-interface` can be
;; anywhere. Those names are read from the source files, and such a class belongs
;; to the namespace whose file names it, wherever it lies.
;;
;; A file that a provided namespace brings in with `load` is provided too: every
;; source file among the provided sources counts, by its path.
;;
;; A provided JAR that ships source has its namespaces compiled here as well. The
;; namespaces found in the left-out JARs are provided too, with one exception: a
;; namespace that something kept also provides (a kept source file, or a kept JAR
;; that bundles the same library) is what the application runs with, and stays.
;;
;; Not covered: a class named by a `gen-class` or `gen-interface` that is not a
;; top-level form (inside `do` or `when`, or what a macro expands to), or that
;; comes after a form the reader cannot read; and the named classes of provided
;; namespaces that come from a JAR, whose source is not read. Such a class is
;; judged by its path alone.
;; ---------------------------------------------------------------------------

(defn resource-path
  "The path a namespace is loaded from, without extension: my-app.core -> my_app/core."
  [ns-name]
  (-> (str ns-name) (str/replace "-" "_") (str/replace "." "/")))

(defn fn-class-path
  "The path the compiler gives a namespace's fn classes: odd/what? -> odd/what_QMARK_."
  [ns-path]
  (-> ns-path (str/replace "/" ".") clojure.lang.Compiler/munge (str/replace "." "/")))

(defn class-files-and-others
  "Every file under dir, as a path relative to it."
  [dir]
  (let [root (.toPath (io/file dir))]
    (->> (file-seq (io/file dir))
         (filter #(.isFile %))
         (map #(str/replace (str (.relativize root (.toPath %))) java.io.File/separator "/")))))

(defn class-files
  "The class files under dir, as paths relative to it."
  [dir]
  (let [root (.toPath (io/file dir))]
    (->> (file-seq (io/file dir))
         (filter #(and (.isFile %) (str/ends-with? (.getName %) ".class")))
         (map #(str/replace (str (.relativize root (.toPath %))) java.io.File/separator "/")))))

(defn namespaces-present
  "The paths of the namespaces compiled into the class files: those with a loader class."
  [files]
  (for [file files :when (str/ends-with? file "__init.class")]
    (subs file 0 (- (count file) (count "__init.class")))))

(defn ns-paths-with-fn-paths
  "Each namespace path with the path of its fn classes, worked out once."
  [ns-paths]
  (mapv (fn [ns-path] {{:path ns-path :fn-path (fn-class-path ns-path)}}) ns-paths))

(defn belongs-to?
  "Whether a class file is one the compiler writes for this namespace."
  [file {{:keys [path fn-path]}}]
  (or (= file (str path "__init.class"))
      (= file (str path ".class"))
      (str/starts-with? file (str path "/"))
      (str/starts-with? file (str path "$"))
      (str/starts-with? file (str fn-path "$"))))

(def lenient-resolver
  "Reads `::alias/name` and the like without knowing the file's aliases."
  (reify clojure.lang.LispReader$Resolver
    (currentNS [_] 'user)
    (resolveClass [_ sym] sym)
    (resolveAlias [_ sym] sym)
    (resolveVar [_ sym] sym)))

(defn read-all-forms
  "The top-level forms of a source file as Clojure reads them, up to the first it cannot read,
  and whether that was all of them."
  [file]
  (with-open [reader (java.io.PushbackReader. (io/reader file))]
    (binding [*default-data-reader-fn* (fn [_ value] value)
              *reader-resolver* lenient-resolver
              *read-eval* false]
      (let [end (Object.)
            unreadable (Object.)]
        (loop [forms []]
          (let [form (try
                       (read {{:read-cond :allow :features #{{:clj}} :eof end}} reader)
                       (catch Exception _ unreadable))]
            (cond
              (identical? end form) [forms true]
              (identical? unreadable form) [forms false]
              :else (recur (conj forms form)))))))))

(defn read-forms
  "The top-level forms of a source file as Clojure reads them, up to the first it cannot read."
  [file]
  (first (read-all-forms file)))

(defn named-class
  "The :name among the options of a gen-class or gen-interface, if there is one."
  [options]
  (when (even? (count options))
    (:name (apply hash-map options))))

(defn named-classes-of-file
  "Map of class file -> namespace path, for the classes this source file names itself."
  [file]
  (let [forms (read-forms file)
        ns-form (first (filter #(and (seq? %) (= 'ns (first %))) forms))
        from-ns (for [clause (rest ns-form)
                      :when (and (seq? clause) (= :gen-class (first clause)))]
                  (named-class (rest clause)))
        from-body (for [form forms
                        :when (and (seq? form)
                                   (contains? #{{'gen-class 'gen-interface 'clojure.core/gen-class 'clojure.core/gen-interface}}
                                              (first form)))]
                    (named-class (rest form)))]
    (when (symbol? (second ns-form))
      (into {{}}
            (for [class-name (concat from-ns from-body) :when class-name]
              [(str (str/replace (str class-name) "." "/") ".class") (resource-path (second ns-form))])))))

(defn named-classes
  "Map of class file -> namespace path, for every class a first-party source file names."
  [src-dirs]
  (into {{}}
        (for [dir src-dirs
              file (file-seq (io/file dir))
              :when (and (.isFile file) (re-find #"\\.cljc?$" (.getName file)))]
          (named-classes-of-file file))))

(defn owner
  "The path of the namespace a class file belongs to, or nil if it cannot be told."
  [file namespaces named]
  (or (named file)
      (->> namespaces
           (filter #(belongs-to? file %))
           (map :path)
           (sort-by count)
           last)))

(defn source-paths
  "The path, without extension, of every Clojure source file under dir."
  [dir]
  (let [root (.toPath (io/file dir))]
    (for [file (file-seq (io/file dir))
          :when (and (.isFile file) (re-find #"\\.cljc?$" (.getName file)))]
      (-> (str (.relativize root (.toPath file)))
          (str/replace java.io.File/separator "/")
          (str/replace #"\\.cljc?$" "")))))

(defn namespaces-in-jars
  "Those of ns-paths that one of the jars provides, as source or as a loader class."
  [ns-paths jars]
  (let [wanted (for [ns-path ns-paths, suffix [".clj" ".cljc" "__init.class"]] [ns-path (str ns-path suffix)])]
    (if (empty? wanted)
      #{{}}
      (reduce (fn [found jar]
                ;; A file that cannot be read as a zip puts nothing into the jar either.
                (try
                  (with-open [zip (java.util.zip.ZipFile. (io/file jar))]
                    (into found (for [[ns-path entry] wanted :when (.getEntry zip entry)] ns-path)))
                  (catch java.io.IOException _ found)))
              #{{}}
              jars))))

(defn provided-from-jars
  "The namespace paths from the left-out JARs whose classes are to go: those compiled into the
  class directory that nothing kept provides as well."
  [files kept-src-dir kept-jars]
  (let [present (set (namespaces-present files))
        ;; A JAR that ships compiled classes has nothing compiled here, and costs nothing more.
        compiled (filter present (map resource-path provided-jar-namespaces))
        kept-as-source (set (source-paths kept-src-dir))
        kept-in-jars (namespaces-in-jars (remove kept-as-source compiled) kept-jars)]
    (remove #(or (kept-as-source %) (kept-in-jars %)) compiled)))

(defn delete-provided-classes!
  "Delete from dir the class files that belong to a provided namespace. Returns how many.
  kept-src-dir and provided-src-dir hold the first-party sources, kept and provided;
  kept-jars are the JARs that go into the jar."
  [dir kept-src-dir provided-src-dir kept-jars]
  (let [files (vec (class-files dir))
        provided (-> (set (map resource-path provided-namespaces))
                     (into (source-paths provided-src-dir))
                     (into (provided-from-jars files kept-src-dir kept-jars)))
        provided-namespaces (ns-paths-with-fn-paths provided)
        ;; A provided namespace counts as present even if its loader class is not there.
        namespaces (ns-paths-with-fn-paths (into provided (namespaces-present files)))
        named (named-classes [kept-src-dir provided-src-dir])
        ;; Few files are anywhere near a provided namespace; only those need an owner found.
        near-provided? (fn [file] (or (contains? named file) (some #(belongs-to? file %) provided-namespaces)))
        doomed (vec (filter #(and (near-provided? %) (contains? provided (owner % namespaces named))) files))]
    (doseq [file doomed]
      (io/delete-file (io/file dir file)))
    ;; Directories left empty would become entries of the jar.
    (doseq [directory (reverse (sort (filter #(.isDirectory %) (file-seq (io/file dir)))))]
      (when (empty? (.list directory))
        (.delete directory)))
    (count doomed)))

;; ---------------------------------------------------------------------------
;; The main class
;;
;; The jar's Main-Class is the class that the main namespace's :gen-class makes.
;; Which class that is, and whether it has a main method that will find a function
;; to call, is read from the namespace's source after it has compiled: so the
;; source is known to be readable, and the class files are there to look at.
;;
;; A message for the user leaves the build as a marked line that the Pants rule
;; picks out of this process's output: see `warn!` and `fail!`.
;; ---------------------------------------------------------------------------

(defn warn!
  "Have Pants log a warning."
  [& parts]
  (println (str "{SCRIPT_WARNING}" (pr-str (apply str parts)))))

(defn fail!
  "Stop the build. The message is all that the user is told."
  [& parts]
  (throw (ex-info (apply str parts) {{::for-the-user true}})))

(defn source-file-of
  "The first-party source file of a namespace, kept or provided, or nil."
  [ns-name]
  (first (for [dir ["src" "provided-src"]
               extension [".clj" ".cljc"]
               :let [file (io/file dir (str (resource-path ns-name) extension))]
               :when (.isFile file)]
           file)))

(defn options-map
  "The options of a gen-class as gen-class takes them: in pairs, a later one replacing an earlier."
  [options]
  (into {{}} (map vec (partition 2 options))))

(defn gen-classes
  "The classes that the forms of a source file generate, each as its options with gen-class's
  defaults filled in: the ns form's :gen-class clause first, then top-level gen-class forms.
  :stated holds the options that were written out."
  [forms]
  (let [ns-form (first (filter #(and (seq? %) (= 'ns (first %))) forms))
        ns-name (when (symbol? (second ns-form)) (second ns-form))
        ;; ns takes the first :gen-class clause and gives it these defaults.
        clause (first (filter #(and (seq? %) (= :gen-class (first %))) (rest ns-form)))
        from-ns (when (and ns-name clause)
                  (let [options (options-map (rest clause))]
                    [(merge {{:name (symbol (str/replace (str ns-name) "-" "_")) :impl-ns ns-name :main true :prefix "-"}}
                            options
                            {{:stated (set (keys options)) :in-ns-form true}})]))
        from-body (for [form forms
                        :when (and (seq? form) (contains? #{{'gen-class 'clojure.core/gen-class}} (first form)))
                        :let [options (options-map (rest form))]
                        :when (:name options)]
                    ;; Outside ns, gen-class looks for the functions in the current namespace
                    ;; unless told otherwise, and makes no main method unless asked.
                    (merge {{:impl-ns (or ns-name (:name options)) :main false :prefix "-"}}
                           options
                           {{:stated (set (keys options)) :in-ns-form false}}))]
    (concat from-ns from-body)))

(defn mentions?
  "Whether the symbol occurs in the forms, anywhere but inside a (comment ...)."
  [forms sym]
  (let [inside? (fn [form] (and (coll? form) (not (and (seq? form) (= 'comment (first form))))))]
    (boolean (some #(= sym %) (tree-seq inside? seq forms)))))

(defn main-function-defined?
  "Whether the function that a generated class's main method calls looks to be there.

  The main method calls the var <prefix>main of the :impl-ns. A defn of it compiles to a class
  of its own, and that class is the first thing looked for. A var made some other way, as in
  (def -main (partial run :x)), has no such class, so the name occurring in the namespace's
  source is taken as well. Where the source is not ours to read, or could not all be read, there
  is no telling, and the answer is yes: a wrong no would stop a build that works."
  [dir {{:keys [impl-ns prefix]}}]
  (let [function (str prefix "main")
        fn-class (str (fn-class-path (resource-path impl-ns)) "$" (clojure.lang.Compiler/munge function) ".class")
        source (source-file-of impl-ns)]
    (or (.isFile (io/file dir fn-class))
        (nil? source)
        (let [[forms all-read?] (read-all-forms source)]
          (or (not all-read?) (mentions? forms (symbol function)))))))

(defn validated-main-class
  "The class for the manifest's Main-Class: the one the main namespace's :gen-class makes.
  Stops the build, or warns, when the jar could not be started with it."
  [dir main-ns]
  (let [default (symbol (str/replace (str main-ns) "-" "_"))
        source (source-file-of main-ns)
        [forms all-read?] (if source (read-all-forms source) [[] false])
        candidates (gen-classes forms)
        ;; The class to start is one with a main method, if there is one.
        entry (or (first (filter :main candidates)) (first candidates))
        class-name (str (:name entry))
        function (str (:prefix entry) "main")
        where (if (= (str (:impl-ns entry)) (str main-ns)) "" (str " in `" (:impl-ns entry) "`"))]
    (cond
      ;; Nothing could be read, or not all of it: say nothing that the source may contradict.
      (and (nil? entry) (not all-read?))
      default

      ;; No gen-class to read, yet the class a plain (:gen-class) would make is there: made by a
      ;; gen-class inside another form (a `when`, a macro call), which is compiled all the same.
      (and (nil? entry) (.isFile (io/file dir (str (str/replace (str default) "." "/") ".class"))))
      default

      (and (nil? entry) (mentions? forms 'gen-class))
      (fail! "The main namespace `" main-ns "` calls `gen-class` inside another form, where the class it makes cannot be "
             "read from the source, so the class to start the jar with is not known. Put `(:gen-class ...)` in the `ns` "
             "form, or the `(gen-class ...)` form at the top level of " (.getName source) ".")

      (nil? entry)
      (fail! "The main namespace `" main-ns "` has no `:gen-class`, so compiling it makes no class for the jar to start.\\n\\n"
             "Add one to its `ns` form:\\n\\n"
             "(ns " main-ns "\\n  (:gen-class))\\n\\n"
             "(defn -main [& args]\\n  ...)\\n\\n"
             "Or set `main=\\"clojure.main\\"` on the target, for a jar that is not compiled ahead of time and is started "
             "with `java -jar app.jar -m " main-ns "`.")

      (not (.isFile (io/file dir (str (str/replace class-name "." "/") ".class"))))
      (fail! "The `:gen-class` of the main namespace `" main-ns "` names the class `" class-name "`, but compiling the "
             "namespace did not make `" (str/replace class-name "." "/") ".class`. Check that the `:gen-class` is in the "
             "`ns` form, or is a top-level `(gen-class ...)` form, of " (.getName source) ", where the compiler acts on it.")

      ;; No main method was asked for. Said in so many words, that is the user's business.
      (not (:main entry))
      (do
        (when-not (contains? (:stated entry) :main)
          (warn! "The main namespace `" main-ns "` makes the class `" class-name "` with a `(gen-class ...)` form that does "
                 "not say `:main true`, so the class has no `main` method and the jar cannot be started with `java -jar`. "
                 "Add `:main true` to the form, or `:main false` if the class is not meant to be started."))
        (symbol class-name))

      (main-function-defined? dir entry)
      (symbol class-name)

      ;; A class that implements or extends something is of use without being started: a
      ;; handler that a platform calls, say. Any other can do nothing but be started.
      (some (:stated entry) [:implements :extends :methods])
      (do
        (warn! "The main namespace `" main-ns "` has `:gen-class` but does not define `" function "`" where ", the function "
               "that the `main` method of `" class-name "` calls. Started with `java -jar`, the jar would stop with \\""
               (:impl-ns entry) "/" function " not defined\\". If the class is not meant to be started (it is used through "
               "what it implements or extends), add `:main false` to the `:gen-class` to say so.")
        (symbol class-name))

      :else
      (fail! "The main namespace `" main-ns "` has `:gen-class` but does not define `" function "`" where ", the function "
             "that the `main` method of `" class-name "` calls. Started with `java -jar`, the jar would stop with \\""
             (:impl-ns entry) "/" function " not defined\\".\\n\\n"
             "Define it" where ":\\n\\n"
             "(defn " function " [& args]\\n  ...)\\n\\n"
             "If the class is not meant to be started, add `:main false` to the `:gen-class`."))))

(defn uber-libs
  "The :libs for tools.build's uber: one library, whose :paths are the class directory and
  then the JARs, in order of precedence.

  uber copies the paths of a library in order and keeps the first copy of a file that several
  of them have, so within one library the order of :paths is the precedence. Between libraries
  it goes by the order of the :libs map, and a Clojure map of more than eight entries has no
  order to speak of. Hence one library and not one per JAR."
  [class-dir jar-paths]
  {{'pants/classpath {{:paths (into [class-dir] jar-paths)}}}})

(defn merge-data-readers
  "A conflict handler for uber: merge a data_readers file into the one already there.

  uber's own handler lets the later file's reader replace the earlier one's when both declare
  a tag. This one keeps the earlier: the same precedence as for whole files, so that the
  application's reader beats a library's. (As separate classpath roots, two files declaring a
  tag differently stop Clojure from starting at all; inside one jar there is one file.)"
  [{{:keys [path in existing]}}]
  (binding [*read-eval* false]
    (let [read-readers (fn [text] (or (read-string {{:read-cond :preserve :features #{{:clj}} :eof nil}} text) {{}}))
          ;; `in` is the stream of the JAR being read: copied here, and not closed.
          incoming (let [out (java.io.ByteArrayOutputStream.)]
                     (io/copy in out)
                     (.toString out "UTF-8"))
          merged (merge (read-readers incoming) (read-readers (slurp existing)))]
      {{:write {{path {{:string (with-out-str (pprint/pprint merged))}}}}}})))

;; ---------------------------------------------------------------------------
;; Log4j's plugin files
;;
;; A JAR that has plugins for Log4j 2 (layouts, appenders, lookups) lists them in a binary
;; file, at the same path in every such JAR. Log4j reads all of them from a classpath, and in
;; one jar finds only one, so they are merged. The format, that of Log4j's PluginCache:
;;
;;   int: how many categories, and for each  UTF: its name, int: how many plugins, and for each
;;     UTF: key, UTF: class name, UTF: name, boolean: printable, boolean: defer children
;; ---------------------------------------------------------------------------

(def log4j-plugins-path "META-INF/org/apache/logging/log4j/core/config/plugins/Log4j2Plugins.dat")

(defn read-log4j-plugins!
  "Add the plugins that a stream lists to categories, a map of maps: category -> key -> the
  rest of the plugin's entry. One that is there already stays, as when Log4j reads several files."
  [^java.util.Map categories in]
  (let [data (java.io.DataInputStream. in)]
    (dotimes [_ (.readInt data)]
      (let [category (.readUTF data)
            plugins (or (.get categories category) (java.util.LinkedHashMap.))]
        (.put categories category plugins)
        (dotimes [_ (.readInt data)]
          (let [plugin-key (.readUTF data)]
            (.putIfAbsent ^java.util.Map plugins
                          plugin-key
                          [(.readUTF data) (.readUTF data) (.readBoolean data) (.readBoolean data)])))))))

(defn log4j-plugins-bytes
  [^java.util.Map categories]
  (let [out (java.io.ByteArrayOutputStream.)
        data (java.io.DataOutputStream. out)]
    (.writeInt data (.size categories))
    (doseq [[category ^java.util.Map plugins] categories]
      (.writeUTF data category)
      (.writeInt data (.size plugins))
      (doseq [[plugin-key [class-name plugin-name printable? defer-children?]] plugins]
        (.writeUTF data plugin-key)
        (.writeUTF data class-name)
        (.writeUTF data plugin-name)
        (.writeBoolean data printable?)
        (.writeBoolean data defer-children?)))
    (.toByteArray out)))

(defn merge-log4j-plugins
  "A conflict handler for uber: the plugins of the file already there, and those of the next. Of
  two files that cannot both be read, the one that can."
  [{{:keys [path in existing]}}]
  (let [incoming (java.io.ByteArrayOutputStream.)
        ;; LinkedHashMap: in the order read, so that the file comes out the same each time.
        categories (java.util.LinkedHashMap.)
        read? (fn [file which]
                (try
                  (with-open [stream (java.io.BufferedInputStream. (io/input-stream file))]
                    (read-log4j-plugins! categories stream))
                  true
                  (catch java.io.IOException e
                    (warn! "Several JARs have a list of Log4j plugins, `" path "`, and " which " cannot be read (" (str e) "). "
                           "Log4j will not find the plugins that it lists.")
                    false)))]
    ;; `in` is the stream of the JAR being read: copied here, and not closed.
    (io/copy in incoming)
    (cond
      (not (read? existing "an earlier one"))
      {{:write {{path {{:stream (java.io.ByteArrayInputStream. (.toByteArray incoming))}}}}}}

      (read? (.toByteArray incoming) "a later one")
      {{:write {{path {{:stream (java.io.ByteArrayInputStream. (log4j-plugins-bytes categories))}}}}}})))

;; ---------------------------------------------------------------------------
;; Licence files
;;
;; uber unpacks every JAR into one directory and zips that. It merges the licence
;; and notice files that several JARs have at one path, so nothing need be left out.
;;
;; Two arrangements cannot be unpacked as they are on a file system that takes
;; names differing only in the case of their letters for one name (macOS's,
;; Windows's): a file `META-INF/LICENSE` in one JAR and a directory
;; `META-INF/license/` in another, where the second to arrive cannot be written;
;; and files `META-INF/LICENSE` and `META-INF/license`, which would become one
;; file there and stay two elsewhere. Such files are kept out of the unpacking,
;; and their text is put into the jar as `<path>.txt` instead, merged with any
;; file of that name. This is done on every file system, so that these files are
;; the same in the jar wherever it is built.
;; ---------------------------------------------------------------------------

(def licence-file-names #{{"license" "licence" "notice" "copyright" "copying"}})

(defn jar-entry-names
  "The names of a JAR's entries, as uber takes them: without a leading slash. None for a file
  that cannot be read as a JAR."
  [jar]
  (try
    (with-open [zip (java.util.zip.ZipFile. (io/file jar))]
      (mapv #(str/replace (.getName %) #"^/" "") (enumeration-seq (.entries zip))))
    (catch java.io.IOException _ [])))

(defn licence-file?
  [name]
  (and (not (str/ends-with? name "/"))
       (contains? licence-file-names (str/lower-case (last (str/split name #"/"))))))

(defn licence-files-to-set-aside
  "Of entry names, the licence files that cannot be unpacked as they are: those whose path, the
  case of letters aside, is also a directory's, or another file's that is written differently."
  [names]
  (let [names (distinct names)
        ;; Every directory that an entry is in, and the entry itself where it is a directory.
        directories (into #{{}}
                          (for [name names
                                :let [parts (str/split (str/lower-case name) #"/")]
                                depth (range 1 (if (str/ends-with? name "/") (inc (count parts)) (count parts)))]
                            (str/join "/" (take depth parts))))
        licence-files (filter licence-file? names)
        spellings (group-by str/lower-case licence-files)]
    (vec (filter #(or (contains? directories (str/lower-case %))
                      (> (count (spellings (str/lower-case %))) 1))
                 licence-files))))

(defn set-aside-licences!
  "Keep the licence files that cannot be unpacked as they are out of the jar, and write their
  text into dir as <path>.txt, each text once. Returns what uber needs to know: :exclude, the
  patterns for the files, and :handlers, which have a <path>.txt in a JAR joined to ours."
  [dir jars]
  (let [in-dir (set (class-files-and-others dir))
        ;; In the order of the JARs, so that what follows comes out the same each time.
        names-of-jars (mapv jar-entry-names jars)
        names-by-jar (zipmap jars (map set names-of-jars))
        aside (licence-files-to-set-aside (apply concat (sort in-dir) names-of-jars))
        ;; Paths that differ only in case go to one file.
        groups (vals (reduce (fn [groups path] (update groups (str/lower-case path) (fnil conj []) path))
                             (array-map)
                             aside))
        ;; META-INF/license -> META-INF/LICENSE.txt: the name in capitals, as such files are
        ;; mostly written, so that it meets a LICENSE.txt that some JAR has.
        target-of (fn [paths]
                    (let [path (first paths)
                          name-at (inc (.lastIndexOf path "/"))]
                      (str (subs path 0 name-at) (str/upper-case (subs path name-at)) ".txt")))
        text-in-jar (fn [jar path]
                      (with-open [zip (java.util.zip.ZipFile. (io/file jar))]
                        (when-let [entry (or (.getEntry zip path) (.getEntry zip (str "/" path)))]
                          (str/trim (slurp (.getInputStream zip entry))))))]
    (doseq [paths groups
            :let [texts (distinct
                          (remove str/blank?
                                  (concat
                                    (for [path paths :when (contains? in-dir path)]
                                      (str/trim (slurp (io/file dir path))))
                                    (for [jar jars, path paths :when (contains? (names-by-jar jar) path)]
                                      (text-in-jar jar path)))))
                  target (io/file dir (target-of paths))]
            :when (seq texts)]
      (io/make-parents target)
      (spit target (str (when (.isFile target) "\\n") (str/join "\\n\\n" texts) "\\n") :append true))
    (when (seq aside)
      (println "Licence files put into the jar as <path>.txt, their own names being taken:" (str/join ", " aside)))
    {{:exclude (mapv #(java.util.regex.Pattern/quote %) aside)
      :handlers (into {{}} (for [paths groups] [(java.util.regex.Pattern/quote (target-of paths)) :append-dedupe]))}}))

;; ---------------------------------------------------------------------------
;; Which of a namespace's files is loaded
;;
;; Where a namespace is there both as source and compiled, Clojure looks at the times of the
;; two files, and loads the class only when it is the newer one. In a jar these are the times
;; of the entries, which may be no finer than two seconds.
;;
;; So what was compiled here has to be newer than its source, which can have any time where it
;; comes from a library's JAR. And your source has to be newer than the class that a library has
;; of the same namespace, also where it comes in a JAR, as a file among `resources` does.
;;
;; Between two libraries the times stay as they are. One may well have classes of the other's
;; namespaces, against which its own are compiled: with the source loaded instead, a protocol
;; would be another one than the one that its records implement.
;; ---------------------------------------------------------------------------

(defn namespace-files
  "The sources and loader classes in JARs, by the path of the namespace, in the order of the JARs.
  Paths and names have no leading slash, which uber leaves out too."
  [jars]
  (reduce
    (fn [found jar]
      ;; A file that cannot be read as a zip puts nothing into the jar either.
      (try
        (with-open [zip (java.util.zip.ZipFile. (io/file jar))]
          (reduce
            (fn [found entry]
              (if-let [[_ name path] (re-matches #"/?((.+?)(?:\\.cljc?|__init\\.class))" (.getName entry))]
                (update found path (fnil conj [])
                        {{:jar jar :entry (.getName entry) :name name :time (.getTime entry) :class? (str/ends-with? name ".class")}})
                found))
            found
            (enumeration-seq (.entries zip))))
        (catch java.io.IOException _ found)))
    {{}}
    jars))

(defn copy-sources-that-replace-classes!
  "Copy into dir the source of each namespace that a JAR of the application's own has as source
  alone, and a library compiled. In dir it is compiled if it is needed, and gets the time of the
  application's other sources."
  [dir files-by-path]
  (doseq [[path files] files-by-path
          :let [jar (:jar (first files))
                [of-first-jar of-others] (split-with #(= jar (:jar %)) files)]
          :when (and (own-jars jar)
                     (not-any? :class? of-first-jar)
                     (some :class? of-others)
                     (not-any? #(.exists (io/file dir (str path %))) [".clj" ".cljc"]))
          ;; Of a .clj and a .cljc, Clojure loads the first.
          :let [{{:keys [name entry]}} (first (sort-by :name of-first-jar))
                target (io/file dir name)]]
    (io/make-parents target)
    (with-open [zip (java.util.zip.ZipFile. (io/file jar))
                in (.getInputStream zip (.getEntry zip entry))]
      (io/copy in target))))

(defn set-times!
  "Give the files in dir the time of now, or a later one where it takes that to load the right
  file: a source is newer than the class that a JAR has of its namespace, and a class that was
  compiled here is newer than any source of its namespace."
  [dir files-by-path]
  (let [now (System/currentTimeMillis)
        later 2000
        newest (fn [path class?]
                 (transduce (comp (filter #(= class? (:class? %))) (map :time)) max 0 (files-by-path path)))
        source-time (fn [path] (max now (+ later (newest path true))))]
    (doseq [name (class-files-and-others dir)
            :let [[_ path extension] (re-matches #"(.+?)(\\.cljc?|__init\\.class)" name)]]
      (.setLastModified (io/file dir name)
                        (case extension
                          nil now
                          "__init.class" (+ later (max (source-time path) (newest path false)))
                          (source-time path))))))

(defn compiled-namespaces-in-use
  "The loader classes that Clojure loads from a jar, and not the source beside them, by the
  entries' names. As clojure.lang.RT/load has it, which looks for a .cljc only without a .clj."
  [zip]
  (set (for [entry (enumeration-seq (.entries zip))
             :let [name (.getName entry)]
             :when (str/ends-with? name "__init.class")
             :let [path (subs name 0 (- (count name) (count "__init.class")))
                   source (or (.getEntry zip (str path ".clj")) (.getEntry zip (str path ".cljc")))]
             :when (or (nil? source) (> (.getTime entry) (.getTime source)))]
         name)))

(defn make-reproducible!
  "Write a jar anew, with its entries in the order of their names and at one fixed time: but two
  seconds later, which is as fine as a jar has it, where Clojure loads a class and not the
  source. With the same time for both it would compile the source each time the jar is run."
  [path]
  (let [jar (io/file path)
        written (io/file (str path ".reproducible"))
        ;; An entry has the time of a clock on the wall. So this gives the same one in every time zone.
        time-at (fn [second] (.getTimeInMillis (java.util.GregorianCalendar. 2000 0 1 0 0 second)))
        manifest "META-INF/MANIFEST.MF"]
    (with-open [zip (java.util.zip.ZipFile. jar)
                out (java.util.zip.ZipOutputStream. (io/output-stream written))]
      (let [compiled (compiled-namespaces-in-use zip)]
        ;; The manifest comes first, where a jar that is read as a stream has to have it.
        (doseq [name (sort-by (juxt #(not= manifest %) identity) (map #(.getName %) (enumeration-seq (.entries zip))))]
          (.putNextEntry out (doto (java.util.zip.ZipEntry. name) (.setTime (time-at (if (compiled name) 2 0)))))
          (with-open [in (.getInputStream zip (.getEntry zip name))]
            (io/copy in out))
          (.closeEntry out))))
    (io/delete-file jar)
    (when-not (.renameTo written jar)
      (throw (ex-info (str "Could not rename " written " to " jar) {{}})))))

;; ---------------------------------------------------------------------------
;; Namespaces to compile that the main one does not require
;; ---------------------------------------------------------------------------

(defn check-aot-namespaces-exist!
  "Say which of the namespaces are nowhere to be found, before the compile stops at the first."
  []
  (let [paths (into {{}} (map (juxt resource-path identity)) aot-namespaces)
        found (-> (set (mapcat source-paths ["src" "provided-src"]))
                  (into (namespaces-in-jars (keys paths) compile-jars)))
        missing (sort (map str (vals (apply dissoc paths found))))]
    (when (seq missing)
      (fail! "`aot_namespaces` names " (str/join ", " (map #(str "`" % "`") missing)) ", and neither the code nor the "
             "libraries that the target depends on have " (if (next missing) "such namespaces" "such a namespace") ".\n\n"
             "Pants infers no dependency from that field. Check the spelling, and put what `main` does not lead to in "
             "`dependencies`."))))

(defn delete-aot-entry!
  "Delete the classes of the namespace that was only there to require the others."
  [dir]
  (doseq [file (class-files dir)
          :when (str/starts-with? file (resource-path "{_AOT_ENTRY}"))]
    (io/delete-file (io/file dir file))))

(defn check-aot-namespaces-compiled!
  "Say which of the namespaces the jar will not have compiled. compiled-before are the paths of the
  namespaces that were compiled, those of provided ones included."
  [dir compiled-before kept-jars]
  (let [compiled (-> (set (namespaces-present (class-files dir)))
                     ;; A library that ships its classes is not compiled here.
                     (into (for [jar kept-jars
                                 entry (jar-entry-names jar)
                                 :when (str/ends-with? entry "__init.class")]
                             (subs entry 0 (- (count entry) (count "__init.class"))))))
        missing (sort-by str (remove #(compiled (resource-path %)) aot-namespaces))
        provided (filter #(compiled-before (resource-path %)) missing)
        names (fn [namespaces] (str/join ", " (map #(str "`" % "`") namespaces)))]
    (when (seq provided)
      (fail! "`aot_namespaces` names " (names provided) ", which the `provided` field leaves out of the jar. "
             "Take " (if (next provided) "them" "it") " out of one of the two."))
    (when (seq missing)
      (fail! "`aot_namespaces` names " (names missing) ", for which the compile wrote no classes. That is so when a "
             "namespace is loaded before the compile begins, as by a `user.clj` that the target depends on. If a provided "
             "library has " (if (next missing) "them" "it") " compiled, take " (if (next missing) "them" "it")
             " out of `aot_namespaces`. An entry with a `!` before the name does that where a pattern matches."))))

(defn check-jars-exist!
  "uber passes over a path that does not exist without a word. A JAR missing here is a bug in
  the layout of this build, and the jar would be built without it."
  [jar-paths]
  (doseq [jar jar-paths]
    (when-not (.isFile (io/file jar))
      (throw (ex-info (str "The JAR " jar " is on the classpath but is not among the build's files.") {{}})))))

(defn uberjar [_]
  (try
    ;; Classpaths pre-resolved by Pants - no tools.deps needed
    ;; provided-src contains sources needed for compilation but not packaging
    (let [;; provided-src is on the compile classpath so that the provided namespaces can be
          ;; loaded. Loading one compiles it too; its classes are deleted again below.
          ;; The sources come first and the JARs follow in the order the jar itself will use,
          ;; so the copy of a namespace that is compiled is the copy that would be loaded.
          compile-cp (vec (concat ["src" "provided-src"] (when (seq aot-namespaces) ["{_AOT_ENTRY_DIRECTORY}"]) [class-dir] compile-jars))
          ;; Construct basis maps with required structure
          ;; compile-clj uses :classpath-roots
          compile-basis {{:classpath-roots compile-cp}}
          ;; uber uses :libs map where each lib has :paths
          uber-basis {{:libs (uber-libs class-dir uber-jars)}}
          files-by-path (namespace-files uber-jars)]

      (when aot?
        (println "compile-libs:" (count compile-jars) "JARs"))
      (println "uber-libs:" (count uber-jars) "JARs")
      (check-jars-exist! (concat compile-jars uber-jars))
      (when (.exists (io/file no-class-dir))
        (throw (ex-info (str "The directory " no-class-dir " exists; it is meant not to.") {{}})))

      ;; Clean previous output
      (b/delete {{:path class-dir}})
      (.mkdirs (io/file class-dir))

      ;; Copy source files to class-dir so they're included in the uberjar
      ;; This ensures .clj/.cljc files are available at runtime
      (println "Copying source files to" class-dir)
      (b/copy-dir {{:src-dirs ["src"]
                    :target-dir class-dir}})
      (copy-sources-that-replace-classes! class-dir files-by-path)
      ;; For the compile, which looks into class-dir first, and again below for what it writes.
      (set-times! class-dir files-by-path)

      (when aot?
        ;; AOT compile main namespace (Clojure transitively compiles all required namespaces)
        ;; Note: compile-clj forks a subprocess, so we must provide :java-cmd
        ;; Note: provided-src is on the compile classpath but not in :src-dirs. That keeps its
        ;; source files out of the jar; the namespaces in it are still compiled when loaded.
        (println "Compiling" (str main-ns "..."))
        (check-aot-namespaces-exist!)
        (b/compile-clj {{:basis compile-basis
                         :src-dirs ["src"]
                         :class-dir class-dir
                         :ns-compile (cond-> [main-ns] (seq aot-namespaces) (conj '{_AOT_ENTRY}))
                         :compile-opts compile-opts
                         :java-opts compile-java-opts
                         :java-cmd java-cmd}}))

      ;; A source-only jar is started through clojure.main. A compiled one through the class
      ;; that the main namespace generates, found and checked now that it has compiled.
      (let [main-class (if aot? (validated-main-class class-dir main-ns) 'clojure.main)
            compiled (when (seq aot-namespaces) (set (namespaces-present (class-files class-dir))))]

        ;; The compile also wrote the classes of the provided namespaces it loaded.
        (when (and aot? (or (seq provided-namespaces) (seq provided-jar-namespaces) (seq (source-paths "provided-src"))))
          (let [left-out (delete-provided-classes! class-dir "src" "provided-src" uber-jars)]
            (println "Class files of provided namespaces left out:" left-out)
            ;; A direct-linked call names the class of the function called. For a provided
            ;; namespace that was compiled here from source, that class has just been deleted.
            (when (and (:direct-linking compile-opts) (pos? left-out))
              (warn! "`direct_linking` is on, and " left-out " class files of provided namespaces were compiled from source "
                     "and left out of the jar. Compiled code in the jar that calls a function of those namespaces calls "
                     "its class by name. Where the jar runs, those namespaces therefore have to be there compiled, from "
                     "this same source: loaded from source, their classes are not found by the jar's code "
                     "(NoClassDefFoundError). Turn `direct_linking` off unless the place the jar runs supplies them "
                     "compiled."))))

        (when (seq aot-namespaces)
          (delete-aot-entry! class-dir)
          (check-aot-namespaces-compiled! class-dir compiled uber-jars))

        ;; Build the uberjar from the class directory and the JARs that were named. `uber`
        ;; also merges what several JARs have a file for: META-INF/services, data_readers, notices.
        (set-times! class-dir files-by-path)
        (println "Building uberjar" (str uber-file "...") "Main-Class:" main-class)
        (let [licences (set-aside-licences! class-dir uber-jars)]
          (b/uber {{:basis uber-basis
                    :class-dir no-class-dir
                    :uber-file uber-file
                    :main main-class
                    ;; uber turns the dashes of :main into underscores for the manifest, which
                    ;; is right for a namespace and wrong for a class that :gen-class named
                    ;; with a dash. The class is known exactly here, and what is given here wins.
                    :manifest (assoc extra-manifest "Main-Class" (str main-class))
                    :conflict-handlers (merge {{"^data_readers.clj[c]?$" merge-data-readers
                                               (java.util.regex.Pattern/quote log4j-plugins-path) merge-log4j-plugins}}
                                              (:handlers licences))
                    ;; Only the licence files that cannot be unpacked as they are. The patterns
                    ;; are applied to every JAR and to the class directory.
                    :exclude (:exclude licences)}}))
        (when reproducible?
          (make-reproducible! uber-file)))

      ;; Clean up classes directory
      (b/delete {{:path class-dir}})
      (println "Uberjar built:" uber-file)
      (System/exit 0))

    (catch Exception e
      (when (::for-the-user (ex-data e))
        (println (str "{SCRIPT_ERROR}" (pr-str (.getMessage e))))
        (System/exit 2))
      (println "ERROR:" (.getMessage e))
      (.printStackTrace e)
      (System/exit 1))))

;; Entry point
(uberjar nil)
'''


# Directories of the build's sandbox, beside `src/`, `classes/` and the rest.
_OUTPUT_DIRECTORY = "__out"
_TEMPORARY_DIRECTORY = "__tmp"


@dataclass(frozen=True)
class ToolsBuildUberjarRequest:
    """Request to build an uberjar using tools.build.

    There are two classpaths because what is compiled against is more than what is packaged:
    provided dependencies are compiled against and left out. The runtime classpath is that of
    the targets the jar keeps; a provided JAR that one of them depends on is on it all the
    same, and `left_out_jars` names those.
    """

    main_namespace: str  # Namespace to compile (e.g., my.app.core). Its `:gen-class` says which class starts the jar.
    compile_classpath: Classpath  # All deps including provided (for AOT)
    runtime_classpath: Classpath  # The classpath of what the jar keeps (see `left_out_jars`)
    source_digest: Digest  # Runtime source files to compile (stripped roots)
    provided_source_digest: Digest  # Provided source files (available for compilation, not packaged)
    provided_namespaces: tuple[str, ...]  # Namespaces to exclude from the final JAR
    jdk: JvmJdkField | None = None
    provided_jar_namespaces: tuple[str, ...] = ()  # Namespaces found in the JARs that are left out
    aot: bool = True  # False for a source-only jar: nothing is compiled
    # The file names of the resolve's third-party JARs (the lockfile's). Every other JAR on the
    # classpaths was built from this repository's targets and takes precedence over these.
    third_party_jars: frozenset[str] = frozenset()
    direct_linking: bool = False  # Compile with Clojure's `:direct-linking`
    jar_name: str = "app.jar"  # The file name to give the jar. A name only, with no directory.
    # JAR file names in the order of the classpath that other goals would run this code with.
    # See `jars_in_precedence_order`.
    jar_order: tuple[str, ...] = ()
    # The file names of the JARs on the runtime classpath that `provided` leaves out of the jar.
    left_out_jars: frozenset[str] = frozenset()
    reproducible: bool = False  # Whether the entries have to be sorted and to have fixed times
    aot_namespaces: tuple[str, ...] = ()  # Namespaces to compile besides the main one and what that requires
    manifest: tuple[tuple[str, str], ...] = ()  # More attributes for the jar's manifest


@dataclass(frozen=True)
class ToolsBuildUberjarResult:
    """Result of building an uberjar with tools.build."""

    digest: Digest  # Contains the uberjar, at its root
    jar_path: str  # The JAR's file name in the digest


@rule(desc="Build uberjar with tools.build", level=LogLevel.DEBUG)
async def build_uberjar_with_tools_build(
    request: ToolsBuildUberjarRequest,
    tools_build: ToolsBuildSubsystem,
) -> ToolsBuildUberjarResult:
    """Build an uberjar using tools.build with Pants-provided classpaths.

    This rule:
    1. Fetches the tools.build classpath (tools.build + Clojure + tools.deps)
    2. Sets up a working directory with:
       - build.clj: Generated build script
       - src/: Source files with stripped roots
       - compile-libs/: All JARs including provided (for AOT)
       - uber-libs/: The runtime classpath's JARs (for packaging; the script is told which)
    3. Invokes tools.build via clojure.main to compile and package

    Key insight: tools.build forks a new JVM for AOT compilation with only the
    application's classpath. The tools.build execution classpath is completely
    separate from the application's classpath.
    """
    # 1. Get tools.build classpath and JDK in parallel
    jdk_request = JdkRequest.from_field(request.jdk) if request.jdk else JdkRequest.SOURCE_DEFAULT

    tools_classpath, jdk = await concurrently(
        get_tools_build_classpath(ToolsBuildClasspathRequest(), **implicitly()),
        prepare_jdk_environment(**implicitly({jdk_request: JdkRequest})),
    )

    # tools.build makes its working directories, and the forked compiler any temporary files,
    # under the JVM's temporary directory. That is put inside the sandbox, so that they go when
    # the sandbox goes, and so that the directory tools.build leaves behind and names when a
    # compile fails is one the user can find: under the sandbox, with `--keep-sandboxes`.
    #
    # JVM options have two places to go, for there are two JVMs.
    #
    # `tools_jvm_options` are for the one that runs tools.build and puts the jar together. Pants
    # starts it, and gives it `[jvm].global_options` and a heap of its own choosing, as it does
    # every JVM it starts; `[clojure-tools-build].jvm_options` are added to those.
    #
    # `compile_jvm_options` are for the one tools.build starts to compile in. It inherits nothing,
    # so `[jvm].global_options` are given to it here, and then
    # `[clojure-tools-build].compile_jvm_options`, where `-Xmx` is the user's to set: Pants
    # refuses it for a JVM whose heap it sets, and sets none for this one.
    #
    # The temporary directory comes last in both, where no other setting of it can undo it.
    temporary_directory_option = f"-Djava.io.tmpdir={_TEMPORARY_DIRECTORY}"
    # Most times in a JAR are those of a clock on the wall, without a time zone, and some have one.
    # Which of two is later must not depend on where the jar is built. Both JVMs need the option:
    # the first sets times of files that the second compares with those in the JARs.
    time_zone_option = ("-Duser.timezone=UTC",) if request.reproducible else ()
    tools_jvm_options = (*tools_build.jvm_options, *time_zone_option, temporary_directory_option)
    compile_jvm_options = (*jdk.global_jvm_options, *tools_build.compile_jvm_options, *time_zone_option, temporary_directory_option)
    timeout = tools_build.timeout

    # 2. Generate build script
    # tools.build's compile-clj forks a subprocess, so we need to provide the path
    # to the Java executable. In the Pants sandbox, Coursier sets up the JDK at
    # __java_home via a symlink created by the jdk preparation script.
    java_cmd = f"{JdkEnvironment.java_home}/bin/java"
    compile_jars = (
        jars_in_precedence_order(request.compile_classpath.args(), request.third_party_jars, request.jar_order) if request.aot else ()
    )
    # Which JARs go into the jar is decided here, by file name: a JAR's name says exactly which
    # artifact or target it is. A JAR that kept code depends on is on the runtime classpath
    # whether or not it is provided, so the classpath alone does not decide it.
    uber_jars = tuple(
        jar
        for jar in jars_in_precedence_order(request.runtime_classpath.args(), request.third_party_jars, request.jar_order)
        if jar not in request.left_out_jars
    )
    build_script = generate_build_script(
        main_ns=request.main_namespace,
        java_cmd=java_cmd,
        provided_namespaces=request.provided_namespaces,
        provided_jar_namespaces=request.provided_jar_namespaces,
        class_dir="classes",
        uber_file=f"{_OUTPUT_DIRECTORY}/{request.jar_name}",
        compile_jvm_options=compile_jvm_options,
        aot=request.aot,
        direct_linking=request.direct_linking,
        reproducible=request.reproducible,
        manifest=request.manifest,
        compile_jars=tuple(f"compile-libs/{jar}" for jar in compile_jars),
        uber_jars=tuple(f"uber-libs/{jar}" for jar in uber_jars),
        own_jars_count=sum(jar not in request.third_party_jars for jar in uber_jars),
    )

    # 3. Create working directory structure
    # Structure:
    #   build.clj           <- Generated build script
    #   src/                <- Runtime source files (to be compiled and packaged)
    #   provided-src/       <- Provided source files (available for compilation, not packaged)
    #   aot-namespaces.edn, aot-entry/  <- More namespaces to compile, and one that requires them
    #   compile-libs/       <- All JARs including provided (for AOT)
    #   uber-libs/          <- The runtime classpath's JARs (for packaging; the script is told which)

    aot_files = (
        [
            FileContent(_AOT_NAMESPACES_FILE, f"[{'\n '.join(request.aot_namespaces)}]\n".encode()),
            FileContent(f"{_AOT_ENTRY_DIRECTORY}/{munge_namespace(_AOT_ENTRY)}.clj", _AOT_ENTRY_SOURCE.encode()),
        ]
        if request.aot_namespaces
        else []
    )
    build_script_digest = await create_digest(
        CreateDigest([FileContent("build.clj", build_script.encode()), *aot_files, Directory(_TEMPORARY_DIRECTORY)]),
    )

    # Put runtime sources under src/ (these get compiled and packaged)
    src_digest = await add_prefix(AddPrefix(request.source_digest, "src"))

    # Put provided sources under provided-src/ (on classpath for compilation, not packaged)
    provided_src_digest = await add_prefix(AddPrefix(request.provided_source_digest, "provided-src"))

    # Put compile-time JARs under compile-libs/. A source-only jar compiles nothing.
    if request.aot:
        compile_jars_digest = await merge_digests(MergeDigests(request.compile_classpath.digests()))
        compile_libs_digest = await add_prefix(AddPrefix(compile_jars_digest, "compile-libs"))
    else:
        compile_libs_digest = EMPTY_DIGEST

    # Put runtime JARs under uber-libs/
    runtime_jars_digest = await merge_digests(MergeDigests(request.runtime_classpath.digests()))
    uber_libs_digest = await add_prefix(AddPrefix(runtime_jars_digest, "uber-libs"))

    # Merge everything
    input_digest = await merge_digests(
        MergeDigests(
            [
                build_script_digest,
                src_digest,
                provided_src_digest,
                compile_libs_digest,
                uber_libs_digest,
            ]
        ),
    )

    # 4. Run tools.build
    # NOTE: tools_classpath contains tools.build + ALL its transitive deps:
    #   - org.clojure:clojure (provides clojure.main entry point)
    #   - org.clojure:tools.deps
    #   - org.clojure:tools.namespace
    #   - org.slf4j:slf4j-nop
    # These are resolved automatically by Coursier.
    # This is SEPARATE from the application classpath (compile-libs/uber-libs).
    #
    # We mount the tools classpath digest at a prefix and use classpath_entries(prefix)
    # to get the properly prefixed paths.
    toolcp_relpath = "__toolcp"
    extra_immutable_input_digests = {
        toolcp_relpath: tools_classpath.digest,
    }

    process = JvmProcess(
        jdk=jdk,
        classpath_entries=tools_classpath.classpath_entries(toolcp_relpath),
        argv=["clojure.main", "build.clj"],
        input_digest=input_digest,
        extra_immutable_input_digests=extra_immutable_input_digests,
        output_files=(),
        description=f"Build uberjar for {request.main_namespace}",
        timeout_seconds=timeout,
        level=LogLevel.DEBUG,
        extra_env={},
        extra_jvm_options=tools_jvm_options,
        extra_nailgun_keys=(),
        output_directories=(_OUTPUT_DIRECTORY,),
        cache_scope=None,
        use_nailgun=False,
    )

    process_obj = await jvm_process(**implicitly({process: JvmProcess}))
    result = await execute_process(process_obj, **implicitly())

    stdout = result.stdout.decode("utf-8", errors="replace")
    logger.debug(f"Output of the tools.build process for {request.main_namespace}:\n{stdout}")
    for warning in script_messages(stdout, SCRIPT_WARNING):
        logger.warning(warning)

    if result.exit_code != 0:
        # What the script found wrong and has put into words is all there is to say.
        errors = script_messages(stdout, SCRIPT_ERROR)
        if errors:
            raise ValueError("\n\n".join(errors))
        stderr = result.stderr.decode("utf-8", errors="replace")
        # A process that runs out of time is killed, and comes back with the exit code of a
        # SIGTERM. (A JVM that exits by itself never has a negative exit code.)
        if timeout is not None and timeout > 0 and result.exit_code == -signal.SIGTERM:
            raise Exception(
                f"Building the jar for {request.main_namespace} did not finish within {timeout} seconds and was stopped.\n\n"
                + (
                    "Compiling loads the main namespace, those of `aot_namespaces` and every namespace they require. A form at "
                    "the top level of one of them probably never returns: one that starts a server, waits for input or sleeps. Such a "
                    "form belongs inside a function that `-main` calls. "
                    if request.aot
                    else ""
                )
                + "If the build is only slow, raise `[clojure-tools-build].timeout`.\n\n"
                f"Stdout:\n{stdout}\n\n"
                f"Stderr:\n{stderr}\n"
            )
        raise Exception(
            f"tools.build failed for {request.main_namespace}.\n\n"
            + (
                "Common causes:\n  - Syntax errors in namespace code\n  - Missing dependencies\n  - Circular namespace dependencies\n\n"
                if request.aot
                else ""
            )
            + f"Stdout:\n{stdout}\n\n"
            f"Stderr:\n{stderr}\n"
        )

    if result.output_digest == EMPTY_DIGEST:
        raise Exception(
            f"tools.build finished without an error for {request.main_namespace}, and without writing a jar.\n\nStdout:\n{stdout}\n"
        )
    return ToolsBuildUberjarResult(
        digest=await remove_prefix(RemovePrefix(result.output_digest, _OUTPUT_DIRECTORY)),
        jar_path=request.jar_name,
    )


def rules():
    return collect_rules()
