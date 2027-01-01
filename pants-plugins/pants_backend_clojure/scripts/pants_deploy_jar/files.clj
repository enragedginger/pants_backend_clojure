;; Files in a directory and in JARs, and the namespaces that they are of. A namespace is known here by its path, which is
;; where it is loaded from, without the extension: `my_app/core` for `my-app.core`.

(ns pants-deploy-jar.files
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [pants-deploy-jar.messages :refer [warn!]])
  (:import (java.io File)
           (java.util.zip ZipEntry ZipException ZipFile)))

(defn path-of [ns-name]
  (-> (str ns-name) (str/replace "-" "_") (str/replace "." "/")))

(defn source? [name] (boolean (re-find #"\.cljc?$" name)))

(defn namespace-path
  "The path of the namespace that a file is the source or the loader class of, or nil."
  [name]
  (second (re-matches #"(.+?)(?:\.cljc?|__init\.class)" name)))

(defn files-in
  "Every file under dir, as a path relative to it, in order."
  [dir]
  (let [root (.toPath (io/file dir))]
    (sort (for [^File file (file-seq (io/file dir)) :when (.isFile file)]
            (str/replace (str (.relativize root (.toPath file))) File/separator "/")))))

(def files-of-jar
  "The files in a JAR, in its order. None if it cannot be read as one: nothing can be loaded from it either."
  (memoize
   (fn [jar]
     (when-let [zip (try (ZipFile. (io/file jar))
                         (catch ZipException e
                           (warn! "`" (.getName (io/file jar)) "` cannot be read as a JAR (" (.getMessage e) "), so the jar has "
                                  "nothing of it.")))]
       (vec (for [^ZipEntry entry (enumeration-seq (.entries ^ZipFile zip)) :when (not (.isDirectory entry))]
              {:name (str/replace (.getName entry) #"^/" "")
               :from jar
               :time (.getTime entry)
               :open #(.getInputStream ^ZipFile zip entry)}))))))

(defn names-in [jars] (map :name (mapcat files-of-jar jars)))
