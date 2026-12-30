;; Three changes to Clojure's compiler, made in copies of its classes that go before them on the
;; classpath of the "compile" step, and of no other. With the first two the same code always gives
;; the same classes. Both are for the objects that the JVM gives a random hash code. (An option of
;; the JVM, `-XX:hashCode`, does so for every object, and so breaks code that tells objects apart by
;; `System/identityHashCode`, as a macro can do.)
;;
;; 1. What a function closes over is put in the order of the hash codes of `LocalBinding` objects.
;;    Each now has the number of its local.
;; 2. `gen-class` puts methods and fields in the order of maps with classes in their keys. In
;;    Clojure's own maps a class now has the hash code of its name. `Util` has two functions for
;;    hash codes, and both have to say the same: Clojure fills the cache of a protocol by one and
;;    looks in it by the other, and a call that never finds its class there takes 150 times as long.
;; 3. Classes are given to the function `precompile/write-class`, and not written to files. The name
;;    of a function has the names of all those around it, so that of one within many can be too long
;;    for a file, though not for a JAR.

(require '[clojure.java.io :as io])
(import '(clojure.asm ClassReader ClassVisitor ClassWriter Label MethodVisitor Opcodes))

(defn change [class-name changes-of]
  (let [file (str class-name ".class")
        writer (ClassWriter. ClassWriter/COMPUTE_MAXS)
        out (io/file "changed" file)]
    (with-open [in (io/input-stream (io/resource file))]
      (.accept (ClassReader. in) (changes-of writer) 0))
    (io/make-parents out)
    (with-open [stream (io/output-stream out)]
      (.write stream (.toByteArray writer)))))

(change "clojure/lang/Compiler$LocalBinding"
        (fn [^ClassWriter writer]
          (doto (.visitMethod writer Opcodes/ACC_PUBLIC "hashCode" "()I" nil nil)
            (.visitCode)
            (.visitVarInsn Opcodes/ALOAD 0)
            (.visitFieldInsn Opcodes/GETFIELD "clojure/lang/Compiler$LocalBinding" "idx" "I")
            (.visitInsn Opcodes/IRETURN)
            (.visitMaxs 1 1)
            (.visitEnd))
          writer))

(change "clojure/lang/Util"
        (fn [^ClassWriter writer]
          (proxy [ClassVisitor] [Opcodes/ASM4 writer]
            (visitMethod [access method descriptor signature exceptions]
              (let [^MethodVisitor code (.visitMethod writer access method descriptor signature exceptions)]
                (if (and (#{"hash" "hasheq"} method) (= descriptor "(Ljava/lang/Object;)I"))
                  (proxy [MethodVisitor] [Opcodes/ASM4 code]
                    (visitCode []
                      (let [not-a-class (Label.)]
                        (doto code
                          (.visitCode)
                          (.visitVarInsn Opcodes/ALOAD 0)
                          (.visitTypeInsn Opcodes/INSTANCEOF "java/lang/Class")
                          (.visitJumpInsn Opcodes/IFEQ not-a-class)
                          (.visitVarInsn Opcodes/ALOAD 0)
                          (.visitTypeInsn Opcodes/CHECKCAST "java/lang/Class")
                          (.visitMethodInsn Opcodes/INVOKEVIRTUAL "java/lang/Class" "getName" "()Ljava/lang/String;" false)
                          (.visitMethodInsn Opcodes/INVOKEVIRTUAL "java/lang/String" "hashCode" "()I" false)
                          (.visitInsn Opcodes/IRETURN)
                          (.visitLabel not-a-class)
                          (.visitFrame Opcodes/F_SAME 0 nil 0 nil)))))
                  code))))))

(change "clojure/lang/Compiler"
        (fn [^ClassWriter writer]
          (proxy [ClassVisitor] [Opcodes/ASM4 writer]
            (visitMethod [access method descriptor signature exceptions]
              (let [^MethodVisitor code (.visitMethod writer access method descriptor signature exceptions)]
                (if (= [method descriptor] ["writeClassFile" "(Ljava/lang/String;[B)V"])
                  (do
                    (doto code
                      (.visitCode)
                      (.visitLdcInsn "precompile")
                      (.visitLdcInsn "write-class")
                      (.visitMethodInsn Opcodes/INVOKESTATIC "clojure/lang/RT" "var"
                                        "(Ljava/lang/String;Ljava/lang/String;)Lclojure/lang/Var;" false)
                      (.visitVarInsn Opcodes/ALOAD 0)
                      (.visitVarInsn Opcodes/ALOAD 1)
                      (.visitMethodInsn Opcodes/INVOKEVIRTUAL "clojure/lang/Var" "invoke"
                                        "(Ljava/lang/Object;Ljava/lang/Object;)Ljava/lang/Object;" false)
                      (.visitInsn Opcodes/POP)
                      (.visitInsn Opcodes/RETURN)
                      (.visitMaxs 3 2)
                      (.visitEnd))
                    ;; So that the code that was there is left out.
                    nil)
                  code))))))

(flush)
(System/exit 0)
