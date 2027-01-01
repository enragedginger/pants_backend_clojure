;; Reading and rewriting class files, with Clojure's own copy of ASM.

(ns precompile.class-files
  (:require [clojure.string :as str])
  (:import (clojure.asm ClassReader ClassVisitor ClassWriter MethodVisitor Opcodes)))

(defn with-sorted-methods
  "The class that `proxy` makes has its methods in the order in which the JVM lists those of the class it extends,
  which is not always the same. This puts them in one that is."
  ^bytes [^bytes content]
  (let [reader (ClassReader. content)
        writer (ClassWriter. 0)
        methods (atom (sorted-set))]
    (.accept reader
             (proxy [ClassVisitor] [Opcodes/ASM4 writer]
               (visitMethod [_ method desc _ _] (swap! methods conj [method desc]) nil)
               (visitEnd []))
             0)
    (doseq [wanted @methods]
      (.accept reader
               (proxy [ClassVisitor] [Opcodes/ASM4]
                 (visitMethod [access method desc signature exceptions]
                   (when (= wanted [method desc])
                     (.visitMethod writer access method desc signature exceptions))))
               0))
    (.visitEnd writer)
    (.toByteArray writer)))

(def newest-asm
  "The newest version that Clojure's copy of ASM has. A visitor for an older one throws at the instructions that newer
  versions of Clojure use, such as for a function that is given to Java as a `Predicate`."
  (int (some (fn [n] (try (.getInt (.getField Opcodes n) nil) (catch NoSuchFieldException _))) ["ASM6" "ASM5" "ASM4"])))

(def ^:private class-constant 7)
(def ^:private text-constant 8)

(defn- constants
  "The names of classes, or the texts, among the constants of a class."
  [^ClassReader reader kind]
  (let [buffer (char-array (.getMaxStringLength reader))]
    (into #{}
          (keep (fn [i]
                  (let [at (.getItem reader (int i))]
                    (when (and (pos? at) (= kind (aget (.b reader) (dec at))))
                      (str/replace (.readUTF8 reader at buffer) "/" ".")))))
          (range 1 (.getItemCount reader)))))

(defn- classes-looked-up
  "The names that a class gives to `RT.classForName`: for a class as a value, Clojure's compiler has its name as a text."
  [^ClassReader reader]
  (let [found (atom #{})
        before (atom nil)]
    (.accept reader
             (proxy [ClassVisitor] [newest-asm]
               (visitMethod [_ _ _ _ _]
                 (proxy [MethodVisitor] [newest-asm]
                   (visitLdcInsn [value] (reset! before value))
                   (visitMethodInsn [_ owner method & _]
                     (when (and (= owner "clojure/lang/RT") (= method "classForName") (string? @before))
                       (swap! found conj @before))
                     (reset! before nil)))))
             0)
    @found))

(defn classes-used
  "The names of the classes that a class uses, of those for which `of-interest?` holds."
  [^bytes content of-interest?]
  (let [reader (ClassReader. content)
        ;; Other texts are only what the code says. Most classes have none that is a name of interest.
        looked-up (when (some of-interest? (constants reader text-constant)) (classes-looked-up reader))]
    (filter of-interest? (into (constants reader class-constant) looked-up))))
