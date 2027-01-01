;; What this build is to do: `build_settings` in deploy_jar.py writes it.

(ns pants-deploy-jar.settings)

(def settings
  (binding [*read-eval* false]
    (read-string (slurp "build-settings.edn"))))
