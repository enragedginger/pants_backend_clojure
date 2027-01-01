;; Files in a directory and in JARs, and the namespaces that they are of. A namespace is known here by its path, which is
;; where it is loaded from, without the extension: `my_app/core` for `my-app.core`.

(ns deploy-jar.files
  (:require [clojure.java.io :as io]
            [clojure.string :as str])
  (:import (java.io File IOException)
           (java.util.zip ZipEntry ZipFile)))

(defn resource-path [ns-name]
  (-> (str ns-name) (str/replace "-" "_") (str/replace "." "/")))

(defn fn-class-path
  "The path the compiler gives a namespace's fn classes: odd/what? -> odd/what_QMARK_."
  [ns-path]
  (-> ns-path (str/replace "/" ".") clojure.lang.Compiler/munge (str/replace "." "/")))

(defn class-file-of [class-name]
  (str (str/replace (str class-name) "." "/") ".class"))

(defn files-in
  "Every file under dir, as a path relative to it."
  [dir]
  (let [root (.toPath (io/file dir))]
    (for [^File file (file-seq (io/file dir)) :when (.isFile file)]
      (str/replace (str (.relativize root (.toPath file))) File/separator "/"))))

(defn source-paths
  "The path of every Clojure source file among the names of files."
  [names]
  (keep #(second (re-matches #"(.+)\.cljc?" %)) names))

(defn compiled-paths
  "The paths of the namespaces compiled into the class files: those with a loader class."
  [names]
  (keep #(second (re-matches #"(.+)__init\.class" %)) names))

(defn namespace-path
  "The path of the namespace that a file is the source or the loader class of, or nil."
  [name]
  (second (re-matches #"(.+?)(?:\.cljc?|__init\.class)" name)))

(def entries-of
  "The entries of a JAR, in its order. `uber` leaves out a leading slash, and so does :name. None for a file that cannot be
  read as a JAR: that puts nothing into the jar either."
  (memoize
   (fn [jar]
     (try
       (with-open [zip (ZipFile. (io/file jar))]
         (mapv (fn [^ZipEntry entry]
                 {:jar jar :entry (.getName entry) :name (str/replace (.getName entry) #"^/" "") :time (.getTime entry)})
               (enumeration-seq (.entries zip))))
       (catch IOException _ [])))))

(defn names-in [jars]
  (for [jar jars, entry (entries-of jar)] (:name entry)))

(defn read-entry
  "Calls `f` with the stream of an entry, one of `entries-of`."
  [{:keys [jar entry]} f]
  (with-open [zip (ZipFile. (io/file jar))
              in (.getInputStream zip (.getEntry zip entry))]
    (f in)))

(defn source-file-of
  "The first-party source file of a namespace, kept or provided, or nil."
  [ns-name]
  (first (for [dir ["src" "provided-src"]
               extension [".clj" ".cljc"]
               :let [file (io/file dir (str (resource-path ns-name) extension))]
               :when (.isFile file)]
           file)))
