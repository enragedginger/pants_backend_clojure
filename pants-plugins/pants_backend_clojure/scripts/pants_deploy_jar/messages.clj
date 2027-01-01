;; What the build tells the user. A message leaves it as a marked line, which the Pants rule picks out of this process's
;; output (`script_messages` in deploy_jar.py). It begins with a new line: code of the application may have printed without
;; ending its own.

(ns pants-deploy-jar.messages
  (:require [pants-deploy-jar.settings :refer [settings]]))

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
