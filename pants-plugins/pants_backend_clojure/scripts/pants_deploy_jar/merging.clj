;; Files that are merged if several JARs have them. Each function takes the files in order of precedence, and returns the
;; content of the one that goes into the jar.

(ns pants-deploy-jar.merging
  (:require [clojure.string :as str]
            [pants-deploy-jar.messages :refer [warn!]])
  (:import (java.io BufferedInputStream ByteArrayOutputStream DataInputStream DataOutputStream IOException)))

(defn- text-of [{:keys [open]}]
  (with-open [in (open)] (slurp in)))

(defn- join-texts
  "Each text once, with an empty line between them."
  [files]
  (.getBytes (str (str/join "\n\n" (distinct (map (comp str/trimr text-of) files))) "\n") "UTF-8"))

(defn- merge-data-readers
  "Of a tag that several files have, the first one's reader. As files of their own on a classpath, two that declare a tag
  differently stop Clojure from starting."
  [files]
  ;; Not in the `ns` form: code of the application that uses it and does not require it has to fail as it is compiled.
  (require 'clojure.pprint)
  (let [readers-of #(binding [*read-eval* false]
                      (read-string {:read-cond :preserve :features #{:clj} :eof nil} (text-of %)))]
    ;; Code of the application may have set how much is printed, and then the rest would be missing.
    (binding [*print-length* nil, *print-level* nil, *print-meta* false]
      (.getBytes (with-out-str ((resolve 'clojure.pprint/pprint) (apply merge {} (map readers-of (reverse files))))) "UTF-8"))))

;; A JAR that has plugins for Log4j 2 (layouts, appenders, lookups) lists them in a binary file, at the same path in every
;; such JAR. Log4j reads all of them from a classpath, and in one jar finds only one. The format, that of Log4j's PluginCache:
;;
;;   int: how many categories, and for each  UTF: its name, int: how many plugins, and for each
;;     UTF: key, UTF: class name, UTF: name, boolean: printable, boolean: defer children

(defn- log4j-plugins-of
  "For each plugin its category, its key and the rest."
  [{:keys [open name from]}]
  (try
    (with-open [data (DataInputStream. (BufferedInputStream. (open)))]
      (let [each (fn [f] (vec (repeatedly (.readInt data) f)))]
        (reduce into []
                (each (fn []
                        (let [category (.readUTF data)]
                          (each (fn []
                                  [category (.readUTF data)
                                   [(.readUTF data) (.readUTF data) (.readBoolean data) (.readBoolean data)]]))))))))
    (catch IOException e
      (warn! "Several JARs have a list of Log4j plugins, `" name "`, and the one in " from " cannot be read (" e "). "
             "Log4j will not find the plugins that it lists."))))

(defn- merge-log4j-plugins
  "Of a plugin that several files have, the first one's, as when Log4j reads several files."
  [files]
  (let [categories (reduce (fn [categories [category plugin-key plugin]]
                             (update categories category #(assoc (or % (sorted-map)) plugin-key plugin)))
                           (sorted-map)
                           (mapcat log4j-plugins-of (reverse files)))
        out (ByteArrayOutputStream.)
        data (DataOutputStream. out)]
    (.writeInt data (count categories))
    (doseq [[category plugins] categories]
      (.writeUTF data category)
      (.writeInt data (count plugins))
      (doseq [[plugin-key [class-name plugin-name printable? defer-children?]] plugins]
        (run! #(.writeUTF data %) [plugin-key class-name plugin-name])
        (run! #(.writeBoolean data %) [printable? defer-children?])))
    (.toByteArray out)))

(defn merger-for
  "The function that merges the files of this name, if they are to be merged."
  [name]
  (condp re-matches name
    #"data_readers\.cljc?" merge-data-readers
    #"META-INF/services/.*" join-texts
    #"(?i)(META-INF/)?(COPYRIGHT|NOTICE|LICENSE)(\.(txt|md))?" join-texts
    #"META-INF/org/apache/logging/log4j/core/config/plugins/Log4j2Plugins\.dat" merge-log4j-plugins
    nil))
