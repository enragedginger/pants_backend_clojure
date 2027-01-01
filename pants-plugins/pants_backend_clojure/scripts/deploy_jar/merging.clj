;; What `uber` is told about files that several JARs have.

(ns deploy-jar.merging
  (:require [clojure.java.io :as io]
            [clojure.pprint :as pprint]
            [clojure.string :as str]
            [deploy-jar.files :refer [files-in names-in read-entry entries-of]]
            [deploy-jar.messages :refer [warn!]])
  (:import (java.io BufferedInputStream ByteArrayInputStream ByteArrayOutputStream DataInputStream DataOutputStream IOException)
           (java.util LinkedHashMap Map)
           (java.util.regex Pattern)))

(defn merge-data-readers
  "A conflict handler for uber: merge a data_readers file into the one already there.

  uber's own handler lets the later file's reader replace the earlier one's when both declare
  a tag. This one keeps the earlier: the same precedence as for whole files, so that the
  application's reader beats a library's. (As separate classpath roots, two files declaring a
  tag differently stop Clojure from starting at all; inside one jar there is one file.)"
  [{:keys [path in existing]}]
  (binding [*read-eval* false]
    (let [read-readers (fn [text] (or (read-string {:read-cond :preserve :features #{:clj} :eof nil} text) {}))
          ;; `in` is the stream of the JAR being read: copied here, and not closed.
          incoming (let [out (ByteArrayOutputStream.)]
                     (io/copy in out)
                     (.toString out "UTF-8"))
          merged (merge (read-readers incoming) (read-readers (slurp existing)))]
      {:write {path {:string (with-out-str (pprint/pprint merged))}}})))

;; ---------------------------------------------------------------------------
;; Log4j's plugin files
;;
;; A JAR that has plugins for Log4j 2 (layouts, appenders, lookups) lists them in a binary
;; file, at the same path in every such JAR. Log4j reads all of them from a classpath, and in
;; one jar finds only one, so they are merged. The format, that of Log4j's PluginCache:
;;
;;   int: how many categories, and for each  UTF: its name, int: how many plugins, and for each
;;     UTF: key, UTF: class name, UTF: name, boolean: printable, boolean: defer children
;; ---------------------------------------------------------------------------

(def log4j-plugins-path "META-INF/org/apache/logging/log4j/core/config/plugins/Log4j2Plugins.dat")

(defn read-log4j-plugins!
  "Add the plugins that a stream lists to categories, a map of maps: category -> key -> the
  rest of the plugin's entry. One that is there already stays, as when Log4j reads several files."
  [^Map categories in]
  (let [data (DataInputStream. in)]
    (dotimes [_ (.readInt data)]
      (let [category (.readUTF data)
            plugins (or (.get categories category) (LinkedHashMap.))]
        (.put categories category plugins)
        (dotimes [_ (.readInt data)]
          (let [plugin-key (.readUTF data)]
            (.putIfAbsent ^Map plugins
                          plugin-key
                          [(.readUTF data) (.readUTF data) (.readBoolean data) (.readBoolean data)])))))))

(defn log4j-plugins-bytes
  [^Map categories]
  (let [out (ByteArrayOutputStream.)
        data (DataOutputStream. out)]
    (.writeInt data (.size categories))
    (doseq [[category ^Map plugins] categories]
      (.writeUTF data category)
      (.writeInt data (.size plugins))
      (doseq [[plugin-key [class-name plugin-name printable? defer-children?]] plugins]
        (.writeUTF data plugin-key)
        (.writeUTF data class-name)
        (.writeUTF data plugin-name)
        (.writeBoolean data printable?)
        (.writeBoolean data defer-children?)))
    (.toByteArray out)))

(defn merge-log4j-plugins
  "A conflict handler for uber: the plugins of the file already there, and those of the next. Of
  two files that cannot both be read, the one that can."
  [{:keys [path in existing]}]
  (let [incoming (ByteArrayOutputStream.)
        ;; LinkedHashMap: in the order read, so that the file comes out the same each time.
        categories (LinkedHashMap.)
        read? (fn [file which]
                (try
                  (with-open [stream (BufferedInputStream. (io/input-stream file))]
                    (read-log4j-plugins! categories stream))
                  true
                  (catch IOException e
                    (warn! "Several JARs have a list of Log4j plugins, `" path "`, and " which " cannot be read (" (str e) "). "
                           "Log4j will not find the plugins that it lists.")
                    false)))]
    ;; `in` is the stream of the JAR being read: copied here, and not closed.
    (io/copy in incoming)
    (cond
      (not (read? existing "an earlier one"))
      {:write {path {:stream (ByteArrayInputStream. (.toByteArray incoming))}}}

      (read? (.toByteArray incoming) "a later one")
      {:write {path {:stream (ByteArrayInputStream. (log4j-plugins-bytes categories))}}})))

;; ---------------------------------------------------------------------------
;; Licence files
;;
;; uber unpacks every JAR into one directory and zips that. It merges the licence
;; and notice files that several JARs have at one path, so nothing need be left out.
;;
;; Two arrangements cannot be unpacked as they are on a file system that takes
;; names differing only in the case of their letters for one name (macOS's,
;; Windows's): a file `META-INF/LICENSE` in one JAR and a directory
;; `META-INF/license/` in another, where the second to arrive cannot be written;
;; and files `META-INF/LICENSE` and `META-INF/license`, which would become one
;; file there and stay two elsewhere. Such files are kept out of the unpacking,
;; and their text is put into the jar as `<path>.txt` instead, merged with any
;; file of that name. This is done on every file system, so that these files are
;; the same in the jar wherever it is built.
;; ---------------------------------------------------------------------------

(def licence-file-names #{"license" "licence" "notice" "copyright" "copying"})

(defn licence-file?
  [name]
  (and (not (str/ends-with? name "/"))
       (contains? licence-file-names (str/lower-case (last (str/split name #"/"))))))

(defn licence-files-to-set-aside
  "Of entry names, the licence files that cannot be unpacked as they are: those whose path, the
  case of letters aside, is also a directory's, or another file's that is written differently."
  [names]
  (let [names (distinct names)
        ;; Every directory that an entry is in, and the entry itself where it is a directory.
        directories (into #{}
                          (for [name names
                                :let [parts (str/split (str/lower-case name) #"/")]
                                depth (range 1 (if (str/ends-with? name "/") (inc (count parts)) (count parts)))]
                            (str/join "/" (take depth parts))))
        licence-files (filter licence-file? names)
        spellings (group-by str/lower-case licence-files)]
    (vec (filter #(or (contains? directories (str/lower-case %))
                      (> (count (spellings (str/lower-case %))) 1))
                 licence-files))))

(defn set-aside-licences!
  "Keep the licence files that cannot be unpacked as they are out of the jar, and write their
  text into dir as <path>.txt, each text once. Returns what uber needs to know: :exclude, the
  patterns for the files, and :handlers, which have a <path>.txt in a JAR joined to ours."
  [dir jars]
  (let [in-dir (sort (files-in dir))
        aside (licence-files-to-set-aside (concat in-dir (names-in jars)))
        aside? (set aside)
        ;; META-INF/license -> META-INF/LICENSE.txt: the name in capitals, as such files are
        ;; mostly written, so that it meets a LICENSE.txt that some JAR has. Paths that differ only in
        ;; case go to one file, under the directory of the first.
        targets (reduce (fn [targets path]
                          (let [name-at (inc (.lastIndexOf ^String path "/"))]
                            (merge {(str/lower-case path) (str (subs path 0 name-at) (str/upper-case (subs path name-at)) ".txt")}
                                   targets)))
                        {}
                        aside)
        target-of (fn [path] (when (aside? path) (targets (str/lower-case path))))
        texts (concat (for [path in-dir :let [target (target-of path)] :when target]
                        [target (slurp (io/file dir path))])
                      ;; In the order of the JARs, so that what follows comes out the same each time.
                      (for [jar jars, {:keys [name] :as entry} (entries-of jar) :let [target (target-of name)] :when target]
                        [target (read-entry entry slurp)]))]
    (doseq [[target texts] (group-by first texts)
            :let [file (io/file dir target)
                  texts (distinct (remove str/blank? (map (comp str/trim second) texts)))]
            :when (seq texts)]
      (io/make-parents file)
      (spit file (str (when (.isFile file) "\n") (str/join "\n\n" texts) "\n") :append true))
    (when (seq aside)
      (println "Licence files put into the jar as <path>.txt, their own names being taken:" (str/join ", " aside)))
    {:exclude (mapv #(Pattern/quote %) aside)
     :handlers (into {} (for [target (vals targets)] [(Pattern/quote target) :append-dedupe]))}))

(def conflict-handlers
  "By a pattern for the path. uber itself joins META-INF/services and notices."
  {"^data_readers.clj[c]?$" merge-data-readers
   (Pattern/quote log4j-plugins-path) merge-log4j-plugins})
