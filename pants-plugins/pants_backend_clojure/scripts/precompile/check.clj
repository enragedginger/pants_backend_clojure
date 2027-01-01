;; Loads each compiled namespace from its classes, in a fresh JVM, and writes out what is left. Its arguments are the
;; directory that `precompile.compile` wrote to, whose classes.jar is the first on the classpath, and the one to write to:
;;   jars                 the classes of each JAR in a JAR of the same name
;;   precompiled.json     which other JARs each needs, and which namespaces had to stay as source

(ns precompile.check
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [precompile.shared :refer [at-fault one-line root-message run-step surviving unmunged write-jar]])
  (:import (java.io StringWriter)
           (java.util.jar JarFile)))

(defn- json [value]
  (cond (map? value) (str "{" (str/join "," (for [[k v] value] (str (json k) ":" (json v)))) "}")
        (coll? value) (str "[" (str/join "," (map json value)) "]")
        (number? value) (str value)
        :else (str "\"" (str/replace (one-line value) #"[\\\"]" #(str "\\" %)) "\"")))

(defn- broken-among
  "Those that do not load from their classes, with why."
  [compiled]
  (let [context-loader (.getContextClassLoader (Thread/currentThread))
        printed (StringWriter.)]
    (binding [*out* printed *err* printed]
      (into (sorted-map)
            ;; In the order in which they were compiled: some load only after another.
            (for [n (sort-by (comp :order compiled) (keys compiled))
                  :let [problem (try (require (unmunged n)) nil
                                     (catch Throwable thrown (root-message thrown))
                                     ;; A library can set another, or none.
                                     (finally (.setContextClassLoader (Thread/currentThread) context-loader)))]
                  :when problem]
              [n problem])))))

(defn -main [in-dir out-dir]
  (run-step
   (fn []
     (let [{:keys [compiled failed not-compiled assertions-off]} (read-string (slurp (io/file in-dir "compiled.edn")))
           needs (into {} (for [[n {:keys [needs]}] compiled] [n needs]))
           broken (broken-among compiled)
           kept (surviving needs broken)
           ;; Of those that broke, the ones to name are those that need no other that did.
           named (select-keys broken (at-fault (select-keys needs (keys broken))))
           by-jar (into (sorted-map) (group-by (comp :jar compiled) (sort kept)))]
       (with-open [jar (JarFile. (io/file in-dir "classes.jar"))]
         (doseq [[name namespaces] by-jar]
           (write-jar (io/file out-dir "jars" name)
                      (for [n namespaces, entry (:classes (compiled n))]
                        [entry (.readAllBytes (.getInputStream jar (.getEntry jar entry)))]))))
       (spit (io/file out-dir "precompiled.json")
             (json {"namespaces" (count kept)
                    "jars" (into (sorted-map)
                                 (for [[name namespaces] by-jar]
                                   [name (disj (into (sorted-set) (mapcat (comp :jars compiled)) namespaces) name)]))
                    "assertions_off" assertions-off
                    "failed" (into failed named)
                    "from_source" (into not-compiled
                                        (for [n (remove kept (keys compiled))]
                                          [n (or (broken n) (str "it needs " (first (remove kept (needs n)))))]))}))))))
