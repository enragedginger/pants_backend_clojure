;; Writing the jar
;;
;; Of the files with one name, the first counts, in this order: what was compiled here, your sources, your JARs, the
;; libraries' JARs.

(ns pants-deploy-jar.jar
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [pants-deploy-jar.files :refer [files-in files-of-jar namespace-path]]
            [pants-deploy-jar.merging :refer [merger-for]]
            [pants-deploy-jar.settings :refer [settings]])
  (:import (java.io ByteArrayOutputStream)
           (java.time LocalDateTime ZoneId)
           (java.util.jar Manifest)
           (java.util.zip ZipEntry ZipOutputStream)))

(def ^:private left-out
  "Files that are about the JAR that they came in, and some that are there by accident. With the signature of another JAR, a jar
  does not load."
  #"(?x) project\.clj | module-info\.class | .+~ | \.\#.* | .*\.pom | (?:.*/)?(?:\.DS_Store|\.keep)
    | (?i:META-INF/(?:.*\.(?:SF|RSA|DSA|EC|MF) | (?:INDEX\.LIST|DEPENDENCIES)(?:\.txt)?))")

(defn- files-by-name []
  (let [in-directories (for [dir ["classes" "src"], name (files-in dir)]
                         {:name name :from dir :own? true :open #(io/input-stream (io/file dir name))})
        in-jars (for [[index jar] (map-indexed vector (:uber-jars settings)), file (files-of-jar jar)]
                  (assoc file :own? (< index (:own-jars-count settings))))]
    (group-by :name (remove #(re-matches left-out (:name %)) (concat in-directories in-jars)))))

(defn- loaded-from-class?
  "Whether Clojure is to load this class, and not the source of its namespace. It loads the class if that is newer.

  What was compiled here is loaded. Your source is loaded, and not a library's class. Otherwise it stays as it is without
  this jar: one library may well have classes of another's namespaces, against which its own are compiled. With the source
  loaded instead, a protocol would be another one than the one that its records implement."
  [files name]
  (when-let [path (and (str/ends-with? name "__init.class") (namespace-path name))]
    (let [class (first (files name))
          ;; As clojure.lang.RT/load has it, which looks for a .cljc only without a .clj.
          source (some #(first (files (str path %))) [".clj" ".cljc"])]
      (cond
        (or (nil? source) (= "classes" (:from class))) true
        (and (:own? source) (not= (:from source) (:from class))) false
        :else (> (:time class) (:time source))))))

(defn- manifest-of ^bytes [main-class names]
  (let [manifest (Manifest.)
        out (ByteArrayOutputStream.)]
    (doseq [[attribute value] (merge {"Manifest-Version" "1.0"
                                      "Build-Jdk-Spec" (System/getProperty "java.specification.version")}
                                     (when (some #(str/starts-with? % "META-INF/versions/") names) {"Multi-Release" "true"})
                                     (:manifest settings)
                                     {"Main-Class" main-class})]
      (.putValue (.getMainAttributes manifest) attribute value))
    (.write manifest out)
    (.toByteArray out)))

(defn- directories-of
  "Code that lists resources finds them by the entries of their directories."
  [names]
  (into #{} (mapcat (fn [name] (for [i (range (count name)) :when (= \/ (.charAt ^String name i))] (subs name 0 (inc i))))) names))

(defn write-jar! [main-class]
  (let [files (files-by-name)
        ;; A time on the clock, as a jar has it: the same in every time zone.
        time (if (:reproducible settings) (LocalDateTime/of 2000 1 1 0 0) (LocalDateTime/now))]
    (with-open [out (ZipOutputStream. (io/output-stream (:uber-file settings)))]
      (letfn [(add! [^String name ^LocalDateTime time content]
                (.putNextEntry out (doto (ZipEntry. name)
                                     (.setTime (.. time (atZone (ZoneId/systemDefault)) toInstant toEpochMilli))))
                (when content (with-open [in (io/input-stream content)] (io/copy in out)))
                (.closeEntry out))]
        ;; First, where a jar that is read as a stream has to have it.
        (add! "META-INF/MANIFEST.MF" time (manifest-of main-class (keys files)))
        (doseq [name (sort (into (directories-of (keys files)) (keys files)))
                :let [[file & others :as copies] (files name)
                      merge-files (when others (merger-for name))]]
          (add! name
                ;; Two seconds are as fine as a jar has it.
                (if (loaded-from-class? files name) (.plusSeconds time 2) time)
                (cond merge-files (merge-files copies)
                      file ((:open file)))))))))
