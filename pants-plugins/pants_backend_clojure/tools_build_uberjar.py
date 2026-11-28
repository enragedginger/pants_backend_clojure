"""Build uberjars using Clojure tools.build.

This module provides the rule that builds a deploy jar with tools.build, the official Clojure
build library: compiled ahead of time, or source-only (nothing compiled).

Pants/Coursier already resolves all dependencies, so tools.deps is not used for that. We:
1. Lay out compile-time JARs in one directory (includes provided deps)
2. Lay out runtime JARs in another directory (excludes provided deps)
3. Tell tools.build which JARs those are and in what order: see `jars_in_precedence_order`
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from pants.engine.fs import EMPTY_DIGEST, AddPrefix, CreateDigest, Digest, FileContent, MergeDigests
from pants.engine.intrinsics import add_prefix, create_digest, execute_process, merge_digests
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.jvm.classpath import Classpath
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.target_types import JvmJdkField
from pants.util.logging import LogLevel

from pants_backend_clojure.subsystems.tools_build import ToolsBuildClasspathRequest, get_tools_build_classpath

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


def generate_build_script(
    main_ns: str,
    main_class: str,
    java_cmd: str,
    provided_namespaces: tuple[str, ...] = (),
    provided_jar_prefixes: tuple[str, ...] = (),
    provided_jar_namespaces: tuple[str, ...] = (),
    class_dir: str = "classes",
    uber_file: str = "app.jar",
    aot: bool = True,
    compile_jars: tuple[str, ...] = (),
    uber_jars: tuple[str, ...] = (),
) -> str:
    """Generate a tools.build script that uses Pants-provided classpaths.

    This script:
    1. Compiles with `compile_jars` on the classpath (all deps including provided), unless `aot` is off
    2. Packages `uber_jars` (those matching `provided_jar_prefixes` are left out)
    3. Only compiles the main namespace - Clojure handles transitive compilation
    4. No tools.deps resolution needed - Pants already resolved everything

    The script is self-contained and only depends on tools.build being on the classpath.

    Args:
        main_ns: The main namespace to compile (e.g., my.app.core)
        main_class: The main class for the manifest (e.g., my.app.core or com.example.MyApp)
        java_cmd: Path to the Java executable (tools.build forks a subprocess for AOT)
        provided_namespaces: Namespaces whose classes are left out of the final JAR, by name
            (e.g., ("api.interface",)). Dashes or underscores, either is taken.
        provided_jar_prefixes: JAR filename prefixes to exclude (e.g., ("org.clojure_clojure_",))
        provided_jar_namespaces: Namespaces found in the JARs that are left out. The classes of
            one of these are left out too, unless something the jar keeps provides it as well.
        aot: Whether to compile. Without it the jar holds the sources and the dependencies'
            JARs and nothing compiled here: a source-only jar, started through `clojure.main`.
        compile_jars: Paths of the JARs to compile against, in classpath order.
        uber_jars: Paths of the JARs whose contents go into the jar, in order of precedence:
            of a file that several have, the first one's copy is kept. The application's own
            sources and compiled classes come before all of them.
        class_dir: Directory for compiled classes
        uber_file: Output uberjar filename
    """
    # The provided namespaces go into the script by name. Which class files belong to them is
    # worked out there, after compilation, from what the compiler wrote: a pattern on the
    # namespace's path cannot tell `a.b` from `a.b-c` or `a.b.c`.
    provided_namespaces_vec = " ".join(json.dumps(ns) for ns in provided_namespaces)
    provided_jar_namespaces_vec = " ".join(json.dumps(ns) for ns in provided_jar_namespaces)
    # A source-only jar says what it is in its manifest. A compiled one has tools.build's own.
    extra_manifest = "" if aot else '"Created-By" "Pants Build System" "X-Source-Only" "true"'

    # Always exclude LICENSE files and META-INF/license (avoids file/dir conflicts)
    exclusion_vec = '#"^LICENSE" #"(?i)^META-INF/license"'

    # Format JAR prefixes as a Clojure vector of strings
    jar_prefixes_vec = " ".join(f'"{p}"' for p in provided_jar_prefixes) if provided_jar_prefixes else ""
    compile_jars_vec = " ".join(json.dumps(jar) for jar in compile_jars)
    uber_jars_vec = " ".join(json.dumps(jar) for jar in uber_jars)

    # Use double braces to escape braces in the f-string
    return f'''
(ns build
  (:require [clojure.tools.build.api :as b]
            [clojure.java.io :as io]
            [clojure.pprint :as pprint]
            [clojure.string :as str]))

(def class-dir "{class_dir}")
(def uber-file "{uber_file}")
(def main-ns '{main_ns})
(def main-class '{main_class})
(def java-cmd "{java_cmd}")
(def exclusion-patterns [{exclusion_vec}])
(def provided-jar-prefixes [{jar_prefixes_vec}])
(def provided-namespaces [{provided_namespaces_vec}])
(def provided-jar-namespaces [{provided_jar_namespaces_vec}])
(def aot? {"true" if aot else "false"})
(def extra-manifest {{{extra_manifest}}})
;; The JARs, in the order Pants worked out: its own before third-party ones, and within each
;; the order of the classpath. Nothing below lists a directory to find them: a directory
;; listing comes in whatever order the file system likes.
(def compile-jars [{compile_jars_vec}])
(def all-uber-jars [{uber_jars_vec}])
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

(defn read-forms
  "The top-level forms of a source file as Clojure reads them, up to the first it cannot read."
  [file]
  (with-open [reader (java.io.PushbackReader. (io/reader file))]
    (binding [*default-data-reader-fn* (fn [_ value] value)
              *reader-resolver* lenient-resolver
              *read-eval* false]
      (let [end (Object.)]
        (loop [forms []]
          (let [form (try
                       (read {{:read-cond :allow :features #{{:clj}} :eof end}} reader)
                       (catch Exception _ end))]
            (if (identical? end form)
              forms
              (recur (conj forms form)))))))))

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

(defn jar-matches-prefix?
  "Check if a JAR path matches any of the provided prefixes."
  [jar-path prefixes]
  (let [jar-name (-> (io/file jar-path) .getName)]
    (some #(str/starts-with? jar-name %) prefixes)))

(defn filter-provided-jars
  "Filter out JARs whose filenames start with any of the provided prefixes."
  [jar-paths prefixes]
  (if (empty? prefixes)
    jar-paths
    (filterv #(not (jar-matches-prefix? % prefixes)) jar-paths)))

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
    (let [;; Filter out provided JARs from uber-libs
          uber-jars (filter-provided-jars all-uber-jars provided-jar-prefixes)
          ;; provided-src is on the compile classpath so that the provided namespaces can be
          ;; loaded. Loading one compiles it too; its classes are deleted again below.
          ;; The sources come first and the JARs follow in the order the jar itself will use,
          ;; so the copy of a namespace that is compiled is the copy that would be loaded.
          compile-cp (vec (concat ["src" "provided-src"] [class-dir] compile-jars))
          ;; Construct basis maps with required structure
          ;; compile-clj uses :classpath-roots
          compile-basis {{:classpath-roots compile-cp}}
          ;; uber uses :libs map where each lib has :paths
          uber-basis {{:libs (uber-libs class-dir uber-jars)}}]

      (when aot?
        (println "compile-libs:" (count compile-jars) "JARs"))
      (println "uber-libs:" (count all-uber-jars) "JARs," (- (count all-uber-jars) (count uber-jars)) "excluded")
      (check-jars-exist! (concat compile-jars all-uber-jars))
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

      (when aot?
      ;; AOT compile main namespace (Clojure transitively compiles all required namespaces)
      ;; Note: compile-clj forks a subprocess, so we must provide :java-cmd
      ;; Note: provided-src is on the compile classpath but not in :src-dirs. That keeps its
      ;; source files out of the jar; the namespaces in it are still compiled when loaded.
      (println "Compiling" (str main-ns "..."))
      (b/compile-clj {{:basis compile-basis
                       :src-dirs ["src"]
                       :class-dir class-dir
                       :ns-compile [main-ns]
                       :java-cmd java-cmd}})

      ;; The compile also wrote the classes of the provided namespaces it loaded.
      (when (or (seq provided-namespaces) (seq provided-jar-namespaces))
        (println "Class files of provided namespaces left out:"
                 (delete-provided-classes! class-dir "src" "provided-src" uber-jars))))

      ;; Build uberjar with runtime classpath (excludes provided deps). `uber` also merges
      ;; what several JARs have a file for: META-INF/services, data_readers, notices.
      (println "Building uberjar" (str uber-file "..."))
      (b/uber {{:basis uber-basis
                :class-dir no-class-dir
                :uber-file uber-file
                :main main-class
                :manifest extra-manifest
                :conflict-handlers {{"^data_readers.clj[c]?$" merge-data-readers}}
                ;; LICENSE files only. These patterns are applied to the contents of the
                ;; dependency JARs too, so nothing about namespaces belongs here.
                :exclude exclusion-patterns}})

      ;; Clean up classes directory
      (b/delete {{:path class-dir}})
      (println "Uberjar built:" uber-file)
      (System/exit 0))

    (catch Exception e
      (println "ERROR:" (.getMessage e))
      (.printStackTrace e)
      (System/exit 1))))

;; Entry point
(uberjar nil)
'''


@dataclass(frozen=True)
class ToolsBuildUberjarRequest:
    """Request to build an uberjar using tools.build.

    The two separate classpaths allow provided dependencies to be available
    during AOT compilation but excluded from the final JAR.
    """

    main_namespace: str  # Namespace to compile (e.g., my.app.core)
    main_class: str  # Main class for manifest (e.g., my.app.core or com.example.MyApp)
    compile_classpath: Classpath  # All deps including provided (for AOT)
    runtime_classpath: Classpath  # Deps excluding provided (for JAR)
    source_digest: Digest  # Runtime source files to compile (stripped roots)
    provided_source_digest: Digest  # Provided source files (available for compilation, not packaged)
    provided_namespaces: tuple[str, ...]  # Namespaces to exclude from the final JAR
    provided_jar_prefixes: tuple[str, ...]  # JAR filename prefixes to exclude (e.g., "org.clojure_clojure_")
    jdk: JvmJdkField | None = None
    provided_jar_namespaces: tuple[str, ...] = ()  # Namespaces found in the JARs that are left out
    aot: bool = True  # False for a source-only jar: nothing is compiled
    # The file names of the resolve's third-party JARs (the lockfile's). Every other JAR on the
    # classpaths was built from this repository's targets and takes precedence over these.
    third_party_jars: frozenset[str] = frozenset()
    # JAR file names in the order of the classpath that other goals would run this code with.
    # See `jars_in_precedence_order`.
    jar_order: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolsBuildUberjarResult:
    """Result of building an uberjar with tools.build."""

    digest: Digest  # Contains the uberjar
    jar_path: str  # Relative path to the JAR in the digest


@rule(desc="Build uberjar with tools.build", level=LogLevel.DEBUG)
async def build_uberjar_with_tools_build(
    request: ToolsBuildUberjarRequest,
) -> ToolsBuildUberjarResult:
    """Build an uberjar using tools.build with Pants-provided classpaths.

    This rule:
    1. Fetches the tools.build classpath (tools.build + Clojure + tools.deps)
    2. Sets up a working directory with:
       - build.clj: Generated build script
       - src/: Source files with stripped roots
       - compile-libs/: All JARs including provided (for AOT)
       - uber-libs/: Runtime JARs excluding provided (for packaging)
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

    # 2. Generate build script
    # tools.build's compile-clj forks a subprocess, so we need to provide the path
    # to the Java executable. In the Pants sandbox, Coursier sets up the JDK at
    # __java_home via a symlink created by the jdk preparation script.
    java_cmd = f"{JdkEnvironment.java_home}/bin/java"
    compile_jars = (
        jars_in_precedence_order(request.compile_classpath.args(), request.third_party_jars, request.jar_order) if request.aot else ()
    )
    uber_jars = jars_in_precedence_order(request.runtime_classpath.args(), request.third_party_jars, request.jar_order)
    build_script = generate_build_script(
        main_ns=request.main_namespace,
        main_class=request.main_class,
        java_cmd=java_cmd,
        provided_namespaces=request.provided_namespaces,
        provided_jar_namespaces=request.provided_jar_namespaces,
        provided_jar_prefixes=request.provided_jar_prefixes,
        class_dir="classes",
        uber_file="app.jar",
        aot=request.aot,
        compile_jars=tuple(f"compile-libs/{jar}" for jar in compile_jars),
        uber_jars=tuple(f"uber-libs/{jar}" for jar in uber_jars),
    )

    # 3. Create working directory structure
    # Structure:
    #   build.clj           <- Generated build script
    #   src/                <- Runtime source files (to be compiled and packaged)
    #   provided-src/       <- Provided source files (available for compilation, not packaged)
    #   compile-libs/       <- All JARs including provided (for AOT)
    #   uber-libs/          <- Runtime JARs excluding provided (for packaging)

    build_script_digest = await create_digest(
        CreateDigest([FileContent("build.clj", build_script.encode())]),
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
        output_files=("app.jar",),
        description=f"Build uberjar for {request.main_namespace}",
        timeout_seconds=600,
        level=LogLevel.DEBUG,
        extra_env={},
        extra_jvm_options=(),
        extra_nailgun_keys=(),
        output_directories=(),
        cache_scope=None,
        use_nailgun=False,
    )

    process_obj = await jvm_process(**implicitly({process: JvmProcess}))
    result = await execute_process(process_obj, **implicitly())

    if result.exit_code != 0:
        stdout = result.stdout.decode("utf-8")
        stderr = result.stderr.decode("utf-8")
        raise Exception(
            f"tools.build failed for {request.main_namespace}.\n\n"
            + (
                "Common causes:\n"
                "  - Syntax errors in namespace code\n"
                "  - Missing dependencies\n"
                "  - Missing (:gen-class) in main namespace\n"
                "  - Circular namespace dependencies\n\n"
                if request.aot
                else ""
            )
            + f"Stdout:\n{stdout}\n\n"
            f"Stderr:\n{stderr}\n"
        )

    return ToolsBuildUberjarResult(
        digest=result.output_digest,
        jar_path="app.jar",
    )


def rules():
    return collect_rules()
