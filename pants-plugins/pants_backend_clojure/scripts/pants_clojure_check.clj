;; Loads the Clojure files of a target for `pants check`, and reports those that do not load.
;;
;; The script has a namespace of its own, and the files are loaded in `user`: a file with no `ns` form
;; defines its vars in whatever namespace is current, and must not be able to redefine the script's.
;;
;; What is printed here is plain ASCII. Pants runs a process without a locale, and a JVM may then
;; encode its output as ASCII: a tick or a cross would come out as "?".

(ns pants-clojure-check
  (:require [clojure.java.io :as io]
            [clojure.main]
            [clojure.string :as str]))

;; Written by `check.py`: the namespaces to require, the files to load that declare none, and lines
;; to print about files that are not loaded. It is read with `clojure.core`, so that the script loads
;; no namespace for its own sake: code that is checked would pass without requiring that one.
(def request
  (binding [*read-eval* false]
    (read-string (slurp "__check_request.edn"))))

(def failed (atom false))
(def error-messages (atom []))

(defn report-failure [what e]
  (reset! failed true)
  (let [msg (str "Failed to load " what ": " (.getMessage e))]
    (swap! error-messages conj msg)
    (println msg)
    (when-let [cause (.getCause e)]
      (println "  Caused by:" (.getMessage cause)))))

(defn check-namespace [ns-sym]
  (try
    (require ns-sym)
    (println (str "Loaded: " ns-sym))
    (catch Exception e
      (report-failure ns-sym e))))

(defn first-form [file]
  (try
    (with-open [reader (java.io.PushbackReader. (io/reader (io/resource file)))]
      (read {:read-cond :allow :eof nil} reader))
    (catch Exception _ nil)))

(defn check-file [file]
  (let [form (first-form file)]
    (if (and (seq? form) (contains? #{'in-ns 'clojure.core/in-ns} (first form)))
      ;; Part of the namespace that loads it. Alone it has nothing to stand on, not even
      ;; clojure.core, so it can only be checked through that namespace.
      (println (str "Skipped: " file " (it starts with in-ns, so it is part of a namespace that loads it and cannot be loaded alone)"))
      (try
        (binding [*ns* (the-ns 'user)]
          (load (str "/" (str/replace file #"\.cljc?$" ""))))
        (println (str "Loaded: " file))
        (catch Exception e
          (report-failure file e))))))

(println "Checking Clojure compilation...")
(println "Namespaces to check:" (count (:namespaces request)))
(when (seq (:files request))
  (println "Files without an ns form to check:" (count (:files request))))
(println)

(doseq [ns-sym (map symbol (:namespaces request))]
  (check-namespace ns-sym))

(doseq [file (:files request)]
  (check-file file))

(doseq [line (:skipped request)]
  (println line))

(println)
(if @failed
  (do
    (println "Check FAILED")
    (println "Errors:")
    (doseq [msg @error-messages]
      (println "  " msg))
    (System/exit 1))
  (do
    (println "Check PASSED - All namespaces loaded successfully")
    (System/exit 0)))
