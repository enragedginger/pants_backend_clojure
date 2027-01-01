;; What the build tells the user. A message leaves it as a marked line, which the Pants rule picks out of this process's
;; output (`script_messages` in tools_build_uberjar.py).

(ns deploy-jar.messages
  (:require [deploy-jar.settings :refer [settings]]))

(defn warn!
  "Have Pants log a warning."
  [& parts]
  (println (str (:warning-marker settings) (pr-str (apply str parts)))))

(defn fail!
  "Stop the build. The message is all that the user is told."
  [& parts]
  (throw (ex-info (apply str parts) {::for-the-user true})))

(defn print-error! [message]
  (println (str (:error-marker settings) (pr-str message))))
