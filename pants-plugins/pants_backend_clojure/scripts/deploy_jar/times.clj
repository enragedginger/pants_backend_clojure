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

(ns deploy-jar.times
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [deploy-jar.files :refer [entries-of files-in namespace-path read-entry]]
            [deploy-jar.settings :refer [settings]])
  (:import (java.util GregorianCalendar)
           (java.util.zip ZipEntry ZipFile ZipOutputStream)))

(defn- class-file? [name] (str/ends-with? name ".class"))

(def ^:private namespace-files
  "The sources and loader classes in the JARs, by the path of the namespace, in the order of the JARs."
  (delay (dissoc (group-by (comp namespace-path :name) (mapcat entries-of (:uber-jars settings))) nil)))

(defn copy-sources-that-replace-classes!
  "Copy into dir the source of each namespace that a JAR of the application's own has as source
  alone, and a library compiled. In dir it is compiled if it is needed, and gets the time of the
  application's other sources."
  [dir]
  (let [own-jars (set (take (:own-jars-count settings) (:uber-jars settings)))]
    (doseq [[path files] @namespace-files
            :let [[of-first-jar of-others] (split-with #(= (:jar (first files)) (:jar %)) files)]
            :when (and (own-jars (:jar (first files)))
                       (not-any? (comp class-file? :name) of-first-jar)
                       (some (comp class-file? :name) of-others)
                       (not-any? #(.exists (io/file dir (str path %))) [".clj" ".cljc"]))
            ;; Of a .clj and a .cljc, Clojure loads the first.
            :let [source (first (sort-by :name of-first-jar))
                  target (io/file dir (:name source))]]
      (io/make-parents target)
      (read-entry source #(io/copy % target)))))

(defn set-times!
  "Give the files in dir the time of now, or a later one where it takes that to load the right
  file: a source is newer than the class that a JAR has of its namespace, and a class that was
  compiled here is newer than any source of its namespace."
  [dir]
  (let [now (System/currentTimeMillis)
        later 2000
        newest (fn [path of-kind?] (transduce (comp (filter (comp of-kind? :name)) (map :time)) max 0 (@namespace-files path)))
        source-time (fn [path] (max now (+ later (newest path class-file?))))]
    (doseq [name (files-in dir) :let [path (namespace-path name)]]
      (.setLastModified (io/file dir name)
                        (cond (nil? path) now
                              (class-file? name) (+ later (max (source-time path) (newest path (complement class-file?))))
                              :else (source-time path))))))

(defn make-reproducible!
  "Write a jar anew, with its entries in the order of their names and at one fixed time: but two
  seconds later, which is as fine as a jar has it, where Clojure loads a class and not the
  source. With the same time for both it would compile the source each time the jar is run."
  [path]
  (let [jar (io/file path)
        written (io/file (str path ".reproducible"))
        times (into {} (map (juxt :name :time)) (entries-of path))
        ;; As clojure.lang.RT/load has it, which looks for a .cljc only without a .clj.
        loaded-from-class? (fn [name]
                             (when-let [path (when (class-file? name) (namespace-path name))]
                               (let [source-time (or (times (str path ".clj")) (times (str path ".cljc")))]
                                 (or (nil? source-time) (> (times name) source-time)))))
        ;; An entry has the time of a clock on the wall. So this gives the same one in every time zone.
        time-at (fn [second] (.getTimeInMillis (GregorianCalendar. 2000 0 1 0 0 second)))]
    (with-open [zip (ZipFile. jar)
                out (ZipOutputStream. (io/output-stream written))]
      ;; The manifest comes first, where a jar that is read as a stream has to have it.
      (doseq [name (sort-by (juxt #(not= "META-INF/MANIFEST.MF" %) identity) (keys times))]
        (.putNextEntry out (doto (ZipEntry. ^String name) (.setTime (time-at (if (loaded-from-class? name) 2 0)))))
        (with-open [in (.getInputStream zip (.getEntry zip name))]
          (io/copy in out))
        (.closeEntry out)))
    (io/delete-file jar)
    (when-not (.renameTo written jar)
      (throw (ex-info (str "Could not rename " written " to " jar) {})))))
