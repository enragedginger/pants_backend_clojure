;; Requires the namespaces of `aot_namespaces`, and is compiled after the main one.
;;
;; To name them all to `compile` would load each again that is loaded already, which defines its
;; protocols and records anew under those that were compiled against them. `require` loads what is
;; not loaded yet, and what is loaded while `compile` runs is compiled.
(ns pants-aot-entry)

(doseq [namespace (read-string (slurp "aot-namespaces.edn"))]
  (require namespace)
  (when-not (find-ns namespace)
    (throw (ex-info (str "`aot_namespaces` names `" namespace "`, and the file that has it declares another namespace. "
                         "Name it as the file does, with a dash where that has one.")
                    {}))))
