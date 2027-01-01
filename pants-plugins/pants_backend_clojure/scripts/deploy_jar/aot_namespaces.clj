;; Namespaces to compile that the main one does not require.

(ns deploy-jar.aot-namespaces
  (:require [clojure.java.io :as io]
            [clojure.string :as str]
            [deploy-jar.files :refer [compiled-paths files-in names-in namespace-path resource-path]]
            [deploy-jar.messages :refer [fail!]]
            [deploy-jar.settings :refer [aot-namespaces settings]]))

(defn check-aot-namespaces-exist!
  "Say which of the namespaces are nowhere to be found, before the compile stops at the first."
  []
  (let [found (when (seq aot-namespaces)
                (into #{} (keep namespace-path) (concat (files-in "src") (files-in "provided-src") (names-in (:compile-jars settings)))))
        missing (sort (map str (remove (comp found resource-path) aot-namespaces)))]
    (when (seq missing)
      (fail! "`aot_namespaces` names " (str/join ", " (map #(str "`" % "`") missing)) ", and neither the code nor the "
             "libraries that the target depends on have " (if (next missing) "such namespaces" "such a namespace") ".\n\n"
             "Pants infers no dependency from that field. Check the spelling, and put what `main` does not lead to in "
             "`dependencies`."))))

(defn delete-aot-entry!
  "Delete the classes of the namespace that was only there to require the others."
  [dir]
  (doseq [file (files-in dir)
          :when (str/starts-with? file (resource-path "pants-aot-entry"))]
    (io/delete-file (io/file dir file))))

(defn check-aot-namespaces-compiled!
  "Say which of the namespaces the jar will not have compiled. compiled-before are the paths of the
  namespaces that were compiled, those of provided ones included."
  [dir compiled-before]
  (let [;; A library that ships its classes is not compiled here.
        compiled (set (compiled-paths (concat (files-in dir) (names-in (:uber-jars settings)))))
        missing (sort-by str (remove #(compiled (resource-path %)) aot-namespaces))
        provided (filter #(compiled-before (resource-path %)) missing)
        names (fn [namespaces] (str/join ", " (map #(str "`" % "`") namespaces)))]
    (when (seq provided)
      (fail! "`aot_namespaces` names " (names provided) ", which the `provided` field leaves out of the jar. "
             "Take " (if (next provided) "them" "it") " out of one of the two."))
    (when (seq missing)
      (fail! "`aot_namespaces` names " (names missing) ", for which the compile wrote no classes. That is so when a "
             "namespace is loaded before the compile begins, as by a `user.clj` that the target depends on. If a provided "
             "library has " (if (next missing) "them" "it") " compiled, take " (if (next missing) "them" "it")
             " out of `aot_namespaces`. An entry with a `!` before the name does that where a pattern matches."))))
