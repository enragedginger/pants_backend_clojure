;; Loads one Clojure file for `pants check`. Its arguments are `namespace` and the namespace to require, or `file` and the
;; path of one that declares none, from its source root. The last is the path of a file to write when it is loaded: code can end
;; the JVM as it is loaded, and with the exit code 0.
;;
;; The script has a namespace of its own, and a file is loaded in `user`: one with no `ns` form
;; defines its vars in whatever namespace is current, and must not be able to redefine the script's.
;;
;; What is printed here is plain ASCII. Pants runs a process without a locale, and a JVM may then
;; encode its output as ASCII: a tick or a cross would come out as "?".

(ns pants-clojure-check
  (:require [clojure.java.io :as io]
            [clojure.main]
            [clojure.string :as str]))

(defn part-of-another?
  "Whether a file starts with `in-ns`. Alone it has nothing to stand on, not even clojure.core, so it can only be
  checked through the namespace that loads it."
  [file]
  (let [form (try
               (with-open [reader (java.io.PushbackReader. (io/reader (io/resource file)))]
                 (read {:read-cond :allow :eof nil} reader))
               ;; What is wrong with it is for loading it to say.
               (catch Exception _ nil))]
    (and (seq? form) (contains? #{'in-ns 'clojure.core/in-ns} (first form)))))

(defn load-by-path [file]
  (binding [*ns* (the-ns 'user)]
    (load (str "/" (str/replace file #"\.cljc?$" "")))))

(let [[kind what finished-path] *command-line-args*]
  (if (and (= kind "file") (part-of-another? what))
    (println (str "Skipped: " what " (it starts with in-ns, so it is part of a namespace that loads it and cannot be loaded alone)"))
    (try
      ;; What is loaded may look at them, to start if it is given any.
      (binding [*command-line-args* nil]
        (if (= kind "file") (load-by-path what) (require (symbol what))))
      (println (str "Loaded: " what))
      (catch Exception e
        (println (str "Failed to load " what ": " (.getMessage e)))
        (when-let [cause (.getCause e)]
          (println "  Caused by:" (.getMessage cause)))
        (flush)
        (System/exit 1))))
  ;; Not with `spit`, which the file can have replaced.
  (.createNewFile (java.io.File. ^String finished-path))
  (flush)
  (System/exit 0))
