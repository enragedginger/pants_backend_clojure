;; Builds a `clojure_deploy_jar`. `deploy_jar.py` starts it in the application's own JVM, with the application's classpath,
;; and lays out its directory:
;;   build-settings.edn             what it is told
;;   src/                           the sources that go into the jar
;;   provided-src/                  those that are only compiled against
;;   classes/, provided-classes/    empty, for what the compiler makes of the two
;; The JARs are where the settings say.

(ns pants-deploy-jar.build
  (:require [pants-deploy-jar.compiling :refer [compile!]]
            [pants-deploy-jar.jar :refer [write-jar!]]
            [pants-deploy-jar.messages :refer [print-error!]]
            [pants-deploy-jar.settings :refer [settings]])
  (:import (clojure.lang ExceptionInfo)))

(defn -main []
  (try
    ;; A source-only jar is started through clojure.main.
    (write-jar! (if (:aot settings) (compile!) "clojure.main"))
    ;; The application's code may have started threads.
    (System/exit 0)
    (catch ExceptionInfo e
      (when-not (:pants-deploy-jar.messages/for-the-user (ex-data e)) (throw e))
      (print-error! (.getMessage e))
      (System/exit 2))))
