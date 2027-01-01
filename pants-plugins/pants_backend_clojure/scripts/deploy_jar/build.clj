;; Builds a `clojure_deploy_jar` with tools.build. `tools_build_uberjar.py` runs it, and lays out its directory:
;;   build-settings.edn   what it is told
;;   src/                 the sources that go into the jar
;;   provided-src/        those that are only compiled against
;;   aot-namespaces.edn, aot-entry/   more namespaces to compile, and one that requires them, if there are any
;;   compile-libs/, uber-libs/        the JARs. The settings say which count, and in what order: nothing here lists a
;;                                    directory to find them, for that comes in whatever order the file system likes

(ns deploy-jar.build
  (:require [clojure.java.io :as io]
            [clojure.tools.build.api :as b]
            [deploy-jar.aot-namespaces :refer [check-aot-namespaces-compiled! check-aot-namespaces-exist! delete-aot-entry!]]
            [deploy-jar.files :refer [compiled-paths files-in]]
            [deploy-jar.main-class :refer [validated-main-class]]
            [deploy-jar.merging :refer [conflict-handlers set-aside-licences!]]
            [deploy-jar.messages :refer [print-error! warn!]]
            [deploy-jar.provided :refer [delete-provided-classes!]]
            [deploy-jar.settings :refer [aot-namespaces settings]]
            [deploy-jar.times :refer [copy-sources-that-replace-classes! make-reproducible! set-times!]]))

(def ^:private class-dir (:class-dir settings))

(defn- check-jars-exist!
  "uber passes over a path that does not exist without a word. A JAR missing here is a bug in
  the layout of this build, and the jar would be built without it."
  [jars]
  (doseq [jar jars]
    (when-not (.isFile (io/file jar))
      (throw (ex-info (str "The JAR " jar " is on the classpath but is not among the build's files.") {})))))

(defn- compile!
  "Compile the main namespace, and with it all that it requires, provided namespaces as well.

  provided-src is on the classpath, and not among the sources, which keeps its files out of the jar. The sources come
  first and the JARs follow in the order the jar itself will use, so the copy of a namespace that is compiled is the copy
  that would be loaded."
  []
  (let [more? (seq aot-namespaces)
        main-ns (symbol (:main-ns settings))]
    (println "Compiling" (str main-ns "...") "with" (count (:compile-jars settings)) "JARs")
    (check-aot-namespaces-exist!)
    (b/compile-clj {:basis {:classpath-roots (vec (concat ["src" "provided-src"] (when more? ["aot-entry"]) [class-dir]
                                                          (:compile-jars settings)))}
                    :src-dirs ["src"]
                    :class-dir class-dir
                    :ns-compile (cond-> [main-ns] more? (conj 'pants-aot-entry))
                    ;; In force for everything that the compile loads. nil is the compiler's own defaults.
                    :compile-opts (when (:direct-linking settings) {:direct-linking true})
                    ;; For the JVM that this starts. It is given nothing of what this one was started with.
                    :java-opts (:compile-jvm-options settings)
                    :java-cmd (:java-cmd settings)})))

(defn- leave-provided-out!
  "Of the classes that the compile wrote, delete those of provided namespaces."
  []
  (let [left-out (delete-provided-classes! class-dir)]
    (when (pos? left-out)
      (println "Class files of provided namespaces left out:" left-out)
      ;; A direct-linked call names the class of the function called. For a provided
      ;; namespace that was compiled here from source, that class has just been deleted.
      (when (:direct-linking settings)
        (warn! "`direct_linking` is on, and " left-out " class files of provided namespaces were compiled from source "
               "and left out of the jar. Compiled code in the jar that calls a function of those namespaces calls "
               "its class by name. Where the jar runs, those namespaces therefore have to be there compiled, from "
               "this same source: loaded from source, their classes are not found by the jar's code "
               "(NoClassDefFoundError). Turn `direct_linking` off unless the place the jar runs supplies them "
               "compiled.")))))

(defn- write-jar!
  "Put the class directory and the JARs into one jar.

  uber copies the paths of a library in order and keeps the first copy of a file that several
  of them have, so within one library the order of :paths is the precedence. Between libraries
  it goes by the order of the :libs map, and a Clojure map of more than eight entries has no
  order to speak of. Hence one library and not one per JAR."
  [main-class]
  (let [{:keys [uber-file uber-jars manifest]} settings
        licences (set-aside-licences! class-dir uber-jars)]
    (println "Building uberjar" (str uber-file "...") "Main-Class:" main-class "with" (count uber-jars) "JARs")
    (b/uber {:basis {:libs {'pants/classpath {:paths (into [class-dir] uber-jars)}}}
             ;; uber insists on a :class-dir and decides for itself where its files rank. This one does not exist, and
             ;; the real one leads the paths above.
             :class-dir "no-classes"
             :uber-file uber-file
             :main main-class
             ;; uber turns the dashes of :main into underscores for the manifest, which
             ;; is right for a namespace and wrong for a class that :gen-class named
             ;; with a dash. The class is known exactly here, and what is given here wins.
             :manifest (assoc manifest "Main-Class" (str main-class))
             :conflict-handlers (merge conflict-handlers (:handlers licences))
             :exclude (:exclude licences)})
    (when (:reproducible settings)
      (make-reproducible! uber-file))))

(defn- build! []
  (check-jars-exist! (concat (:compile-jars settings) (:uber-jars settings)))
  ;; The jar has the sources as well.
  (.mkdirs (io/file class-dir))
  (b/copy-dir {:src-dirs ["src"] :target-dir class-dir})
  (copy-sources-that-replace-classes! class-dir)
  ;; For the compile, which looks into class-dir first, and again below for what it writes.
  (set-times! class-dir)
  (let [main-class (if (:aot settings)
                     (do (compile!) (validated-main-class class-dir (symbol (:main-ns settings))))
                     ;; A source-only jar is started through clojure.main.
                     'clojure.main)
        compiled (set (compiled-paths (files-in class-dir)))]
    (leave-provided-out!)
    (when (seq aot-namespaces)
      (delete-aot-entry! class-dir)
      (check-aot-namespaces-compiled! class-dir compiled))
    (set-times! class-dir)
    (write-jar! main-class)))

(defn -main []
  (try
    (build!)
    (System/exit 0)
    (catch Exception e
      (when (:deploy-jar.messages/for-the-user (ex-data e))
        (print-error! (.getMessage e))
        (System/exit 2))
      (println "ERROR:" (.getMessage e))
      (.printStackTrace e)
      (System/exit 1))))
