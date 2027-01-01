;; Reading and rewriting class files, with Clojure's own copy of ASM.

(ns precompile.class-files
  (:import (clojure.asm ClassReader ClassVisitor ClassWriter Opcodes)))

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
