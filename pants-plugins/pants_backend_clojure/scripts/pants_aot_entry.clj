(ns pants-aot-entry)

(doseq [namespace (read-string (slurp "aot-namespaces.edn"))]
  (require namespace)
  (when-not (find-ns namespace)
    (throw (ex-info (str "`aot_namespaces` names `" namespace "`, and the file that has it declares another namespace. "
                         "Name it as the file does, with a dash where that has one.")
                    {}))))
