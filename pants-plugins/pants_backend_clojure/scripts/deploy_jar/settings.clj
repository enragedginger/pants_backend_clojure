;; What this build is to do: `build_settings` in tools_build_uberjar.py writes it.

(ns deploy-jar.settings
  (:require [clojure.java.io :as io]))

(def settings
  (binding [*read-eval* false]
    (read-string (slurp "build-settings.edn"))))

(def aot-namespaces
  "Namespaces to compile besides the main one and what that requires."
  (let [file (io/file "aot-namespaces.edn")]
    (when (.isFile file)
      (read-string (slurp file)))))
