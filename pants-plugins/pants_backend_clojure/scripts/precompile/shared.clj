;; What the steps of precompiling need. `precompiled_libraries.py` runs them, and says
;; there what is compiled and what stays as source.
;;
;; A namespace is known here by its munged name, which is also what its files are named by.

(ns precompile.shared
  (:require [clojure.java.io :as io]
            [clojure.string :as str])
  (:import (java.net URL)
           (java.time LocalDateTime)
           (java.util.jar JarEntry JarOutputStream)))

(defn munged [n] (str/replace (str n) "-" "_"))

(defn unmunged
  "The name that code has for a namespace."
  [n]
  (symbol (str/replace n "_" "-")))

(defn path-of [n] (str/replace n "." "/"))

(defn source-of ^URL [n] (some #(io/resource (str (path-of n) %)) [".clj" ".cljc"]))

(defn class-of ^URL [n] (io/resource (str (path-of n) "__init.class")))

(defn jar-of
  "The name of the JAR that a file is in, or that this is the location of. Nothing for a file outside a JAR."
  [url]
  (second (re-find #"([^/]+\.jar)(?:!/.*)?$" (str url))))

(defn causes [thrown] (take-while some? (iterate #(.getCause ^Throwable %) thrown)))

(defn root-cause ^Throwable [thrown] (last (causes thrown)))

(defn one-line [text] (str/replace (str text) #"\p{Cntrl}+" " "))

(defn root-message [thrown]
  (let [text (one-line (root-cause thrown))]
    (subs text 0 (min 300 (count text)))))

(defn reaches?
  "Whether `from` is `to`, or leads to it by way of `next-of`."
  [next-of from to]
  (loop [[at & more] [from], seen #{}]
    (cond (nil? at) false
          (= at to) true
          (seen at) (recur more seen)
          :else (recur (concat (next-of at) more) (conj seen at)))))

(defn at-fault
  "Of `failed`, a map of namespaces that failed to those that each needs, the ones to name: what needs another that
  failed does not say more, unless they need each other in a circle."
  [failed]
  (into #{}
        (keep (fn [[n needs]] (when (every? #(or (not (contains? failed %)) (reaches? failed % n)) needs) n)))
        failed))

(defn surviving
  "The namespaces in `needs`, a map of each to those it needs, that are left without those that are `lost?`: what
  needs one that is lost is lost too."
  [needs lost?]
  (loop [kept (into #{} (remove lost?) (keys needs))]
    (let [there? (fn [n] (if (contains? needs n) (kept n) (not (lost? n))))
          fewer (into #{} (filter #(every? there? (needs %))) kept)]
      (if (= fewer kept) kept (recur fewer)))))

(defn write-jar
  "Writes a JAR with `entries`, a map of names to bytes: the same bytes for the same entries. They are newer than any
  source, for `require` takes the newer of the two."
  [file entries]
  (io/make-parents file)
  (with-open [jar (JarOutputStream. (io/output-stream file))]
    (doseq [[^String entry ^bytes content] (into (sorted-map) entries)]
      (.putNextEntry jar (doto (JarEntry. entry) (.setTimeLocal (LocalDateTime/of 2099 1 1 0 0))))
      (.write jar content)
      (.closeEntry jar))))

(defn run-step
  "Runs a step and ends the JVM, also if it fails: a library can have started threads that keep it alive."
  [step]
  (try
    ;; As a script has it, and so the JVM of a test. Classes that are made as code runs are found with it.
    (with-bindings {clojure.lang.Compiler/LOADER (clojure.lang.RT/makeClassLoader)}
      (step))
    (flush)
    (System/exit 0)
    (catch Throwable thrown
      (binding [*out* *err*]
        (println (root-message thrown))
        (doseq [frame (take 15 (.getStackTrace (root-cause thrown)))] (println "  at" (str frame)))
        (flush))
      (System/exit 1))))
