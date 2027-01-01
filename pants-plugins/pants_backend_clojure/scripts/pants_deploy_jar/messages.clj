;; What the build tells the user. A message leaves it as a marked line, which the Pants rule picks out of this process's
;; output (`script_messages` in deploy_jar.py). It begins with a new line: code of the application may have printed without
;; ending its own. What the code of the application throws is printed for a reader instead.

(ns pants-deploy-jar.messages
  (:require [clojure.string :as str]
            [pants-deploy-jar.settings :refer [settings]]))

(def ^:private out
  "Where Pants reads them. Code of the application may put something else in the place of `*out*`."
  *out*)

(defn- print-line! [marker message]
  (binding [*out* out]
    (println (str "\n" marker (pr-str message)))))

(defn warn!
  "Have Pants log a warning."
  [& parts]
  (print-line! (:warning-marker settings) (apply str parts)))

(defn fail!
  "Stop the build. The message is all that the user is told."
  [& parts]
  (throw (ex-info (apply str parts) {::for-the-user true})))

(defn print-error! [message]
  (print-line! (:error-marker settings) message))

(defn what-was-thrown
  "What the compiler has to say. It names the file, except where code of the application threw as it was loaded."
  [thrown]
  ;; Clojure has `err->msg` since 1.10, and `{:clojure.error/keys [...]}` since 1.9.
  (let [message ((or (resolve 'clojure.main/err->msg) str) thrown)
        {:keys [:clojure.error/phase :clojure.error/source :clojure.error/line]} (ex-data thrown)]
    (str (str/trimr message) (when (and source (= :execution phase)) (str "\nWhile loading " source ":" line)))))

(defn print-thrown!
  "With the stack trace of the cause. `clojure.main` would print some hundred lines of EDN first."
  [thrown]
  ;; Not in the `ns` form: code of the application that uses it and does not require it has to fail as it is compiled.
  (require 'clojure.stacktrace)
  (let [causes (take-while some? (iterate #(.getCause ^Throwable %) thrown))]
    (binding [*out* *err*, *print-length* 10, *print-level* 4]
      (println (str (what-was-thrown thrown) "\n"))
      ;; Those between the first and the last, which `what-was-thrown` and the stack trace tell of.
      (doseq [^Throwable cause (butlast (rest causes))] (println (str (.getName (class cause)) ": " (.getMessage cause))))
      ((resolve 'clojure.stacktrace/print-stack-trace) (last causes) 20)
      (flush))))
