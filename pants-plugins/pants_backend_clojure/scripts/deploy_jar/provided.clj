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
;; A class file belongs to the namespace with the longest path it starts with,
;; where what follows is `__init.class`, `$`, `/` or `.class`. So `a/b_c$f.class` is not `a.b`'s, and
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

(ns deploy-jar.provided
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [deploy-jar.files :refer [class-file-of compiled-paths files-in fn-class-path names-in namespace-path resource-path source-paths]]
            [deploy-jar.settings :refer [settings]]
            [deploy-jar.source :refer [declared-namespace generated-classes read-all-forms]])
  (:import (java.io File)))

(defn- declarations
  "For each Clojure file in the directories, the :path of the namespace it declares, and the class files that it :names
  itself."
  [dirs]
  (for [dir dirs
        file (files-in dir) :when (re-find #"\.cljc?$" file)
        :let [[forms] (read-all-forms (io/file dir file))
              ns-name (declared-namespace forms)]
        :when ns-name]
    {:path (resource-path ns-name) :names (map class-file-of (generated-classes forms))}))

(defn- paths-before
  "What a class file's namespace can be by its name, the longest path first."
  [^String file]
  (for [end (range (dec (count file)) 0 -1)
        :when (case (.charAt file end)
                (\/ \$) true
                (\_ \.) (contains? #{"__init.class" ".class"} (subs file end))
                false)]
    (subs file 0 end)))

(defn- file-name [path] (str/replace path #".*/" ""))

(defn- compiled-from-left-out-jars
  "Of the paths of compiled namespaces, those in the JARs that are compiled against and do not go into the jar, but for
  those that the jar has from elsewhere."
  [compiled]
  (let [{:keys [compile-jars uber-jars]} settings
        kept-jars (set (map file-name uber-jars))
        kept (into (set (source-paths (files-in "src"))) (keep namespace-path) (names-in uber-jars))]
    (into #{}
          (comp (keep namespace-path) (filter compiled) (remove kept))
          (names-in (remove (comp kept-jars file-name) compile-jars)))))

(defn delete-provided-classes!
  "Delete from dir the class files that belong to a provided namespace. Returns how many."
  [dir]
  (let [files (filterv #(str/ends-with? % ".class") (files-in dir))
        compiled (set (compiled-paths files))
        provided-sources (files-in "provided-src")
        provided-declarations (when (seq provided-sources) (declarations ["provided-src"]))
        provided (-> (compiled-from-left-out-jars compiled)
                     (into (source-paths provided-sources))
                     (into (map :path) provided-declarations))
        ;; A provided namespace counts as present even if its loader class is not there.
        present (into provided compiled)
        path-of (into (zipmap (map fn-class-path present) present) (zipmap present present))
        ;; Every source file is read for it, so not if there is nothing to leave out.
        named (into {}
                    (for [{:keys [path names]} (when (seq provided) (concat (declarations ["src"]) provided-declarations))
                          class-file names]
                      [class-file path]))
        doomed (filterv #(contains? provided (or (named %) (some path-of (paths-before %)))) files)]
    (doseq [file doomed]
      (io/delete-file (io/file dir file)))
    ;; Directories left empty would become entries of the jar.
    (doseq [^File directory (reverse (sort (filter #(.isDirectory ^File %) (file-seq (io/file dir)))))]
      (when (empty? (.list directory))
        (.delete directory)))
    (count doomed)))
