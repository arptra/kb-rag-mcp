// Bundled analyzer. Only this file is executed. Project sources never become bytecode.
import java.io.*;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.*;
import javax.lang.model.element.*;
import javax.lang.model.type.*;
import javax.lang.model.util.Elements;
import javax.tools.*;
import com.sun.source.tree.*;
import com.sun.source.util.*;

class InvestigatorJavac {
    static final class Source extends SimpleJavaFileObject {
        final String text;
        Source(int id, String filename, String text) {
            super(URI.create("mem:///" + id + "/" + filename), Kind.SOURCE);
            this.text = text;
        }
        public CharSequence getCharContent(boolean ignoreEncodingErrors) { return text; }
    }

    private final Trees trees;
    private final Elements elements;
    private final CompilationUnitTree root;
    private final List<ExecutableElement> methods = new ArrayList<>();
    private final List<CompilationUnitTree> units = new ArrayList<>();
    private final int first, last;

    private InvestigatorJavac(JavacTask task, int first, int last) throws IOException {
        this.first = first;
        this.last = last;
        task.parse().forEach(units::add);
        root = units.get(0);
        trees = Trees.instance(task);
        elements = task.getElements();
        task.analyze();
        for (CompilationUnitTree unit : units) {
            new TreePathScanner<Void,Void>() {
                public Void visitMethod(MethodTree method, Void unused) {
                    if (method.getBody() != null) {
                        Element element = trees.getElement(getCurrentPath());
                        if (element instanceof ExecutableElement exe) methods.add(exe);
                    }
                    return super.visitMethod(method, unused);
                }
            }.scan(unit, null);
        }
    }

    private int line(CompilationUnitTree unit, Tree node, boolean end) {
        SourcePositions pos = trees.getSourcePositions();
        long offset = end ? pos.getEndPosition(unit, node) - 1 : pos.getStartPosition(unit, node);
        return offset < 0 ? -1 : (int)unit.getLineMap().getLineNumber(offset);
    }

    private void emit(int at, ExecutableElement target, String relation) {
        TreePath path = trees.getPath(target);
        if (path == null || !(path.getLeaf() instanceof MethodTree declaration)) return;
        CompilationUnitTree unit = path.getCompilationUnit();
        int n = line(unit, declaration, false);
        if (n < 1) return;
        String signature = target.getEnclosingElement() + "#" + target;
        System.out.println("C\t" + at + "\t" + units.indexOf(unit) + "\t" + n + "\t" +
                relation + "\t" + signature);
    }

    private void resolve(TreePath path, int at) {
        Element selected = trees.getElement(path);
        if (!(selected instanceof ExecutableElement target)) return;
        TreePath source = trees.getPath(target);
        if (source == null) return; // Library methods cannot provide an allowed source location.
        emit(at, target, target.getModifiers().contains(Modifier.ABSTRACT) ? "DECLARES" : "CALLS");
        if (target.getModifiers().contains(Modifier.STATIC)
                || target.getModifiers().contains(Modifier.FINAL)) return;
        // An override is a possible runtime target, not a claim about a Spring bean.
        for (ExecutableElement candidate : methods) {
            if (candidate == target || !candidate.getSimpleName().equals(target.getSimpleName())) continue;
            if (candidate.getEnclosingElement() instanceof TypeElement type
                    && elements.overrides(candidate, target, type)) emit(at, candidate, "OVERRIDES");
        }
    }

    private String ref(ExpressionTree value, int depth) {
        if (depth > 10) return null;
        if (value instanceof ParenthesizedTree p) return ref(p.getExpression(), depth + 1);
        if (value instanceof IdentifierTree id) return id.getName().toString();
        if (value instanceof MemberSelectTree m) {
            String owner = ref(m.getExpression(), depth + 1);
            return owner == null ? null : owner + "." + m.getIdentifier();
        }
        if (value instanceof MethodInvocationTree c && c.getArguments().isEmpty()
                && c.getMethodSelect() instanceof MemberSelectTree m) {
            String name = m.getIdentifier().toString();
            if (!name.matches("(get|is)[A-Z][A-Za-z0-9_]*")) return null;
            String field = name.substring(name.startsWith("is") ? 2 : 3);
            String owner = ref(m.getExpression(), depth + 1);
            return owner == null ? null : owner + "." + Character.toLowerCase(field.charAt(0)) + field.substring(1);
        }
        return null;
    }

    private String tree(ExpressionTree e, int depth) {
        if (depth > 10) return null;
        if (e instanceof ParenthesizedTree p) return tree(p.getExpression(), depth + 1);
        if (e instanceof LiteralTree literal) {
            Object value = literal.getValue();
            return value instanceof Integer || value instanceof Long || value instanceof Boolean
                    ? value.toString() : null;
        }
        if (e instanceof UnaryTree unary && e.getKind() == Tree.Kind.LOGICAL_COMPLEMENT) {
            String child = tree(unary.getExpression(), depth + 1);
            return child == null ? null : "{\"op\":\"not\",\"args\":[" + child + "]}";
        }
        if (e instanceof BinaryTree expr) {
            String op = switch (expr.getKind()) {
                case LESS_THAN -> "lt";
                case LESS_THAN_EQUAL -> "le";
                case GREATER_THAN -> "gt";
                case GREATER_THAN_EQUAL -> "ge";
                case CONDITIONAL_AND -> "and";
                case CONDITIONAL_OR -> "or";
                case EQUAL_TO -> "eq";
                case NOT_EQUAL_TO -> "ne";
                default -> null;
            };
            if (op == null) return null;
            ExpressionTree a = expr.getLeftOperand(), b = expr.getRightOperand();
            if (a instanceof MethodInvocationTree c && c.getMethodSelect() instanceof MemberSelectTree m
                    && m.getIdentifier().contentEquals("compareTo") && c.getArguments().size() == 1
                    && b instanceof LiteralTree zero && Integer.valueOf(0).equals(zero.getValue())) {
                // Equality/order of arbitrary Comparable implementations isn't numeric.
                TreePath owner = TreePath.getPath(root, m.getExpression());
                TypeMirror t = trees.getTypeMirror(owner);
                if (t == null || !Set.of("java.math.BigDecimal", "java.math.BigInteger",
                        "java.lang.Long", "java.lang.Integer").contains(t.toString())) return null;
                a = m.getExpression();
                b = c.getArguments().get(0);
            } else if (op.equals("eq") || op.equals("ne")) {
                TypeMirror ta = trees.getTypeMirror(TreePath.getPath(root, a));
                TypeMirror tb = trees.getTypeMirror(TreePath.getPath(root, b));
                if (ta == null || tb == null ||
                        !(ta.getKind().isPrimitive() || tb.getKind().isPrimitive())) return null;
            }
            String left = tree(a, depth + 1), right = tree(b, depth + 1);
            if (left == null || right == null) return null;
            return "{\"op\":\"" + op + "\",\"args\":[" + left + "," + right + "]}";
        }
        String id = ref(e, 0);
        return id != null && id.matches("[a-zA-Z_][a-zA-Z_0-9.]{0,63}") ? "\"$" + id + "\"" : null;
    }

    private void inspect(DiagnosticCollector<JavaFileObject> issues) {
        // javac can synthesize a best-effort overload for an invalid invocation.
        // Never feed that recovery symbol back as a resolved call.
        NavigableSet<Long> invalid = new TreeSet<>();
        for (Diagnostic<? extends JavaFileObject> issue : issues.getDiagnostics()) {
            if (issue.getKind() == Diagnostic.Kind.ERROR && issue.getSource() != null
                    && issue.getSource().toUri().equals(root.getSourceFile().toUri())) {
                invalid.add(issue.getLineNumber());
            }
        }
        new TreePathScanner<Void, Void>() {
            private boolean visible(int start, int end) {
                return start >= first && end >= start && end <= last
                        && invalid.subSet((long)start, true, (long)end, true).isEmpty();
            }
            public Void visitMethodInvocation(MethodInvocationTree call, Void unused) {
                int n = line(root, call, false);
                if (visible(n, line(root, call, true))) resolve(getCurrentPath(), n);
                return super.visitMethodInvocation(call, unused);
            }
            public Void visitIf(IfTree condition, Void unused) {
                int n = line(root, condition, false), end = line(root, condition.getCondition(), true);
                if (visible(n, end)) {
                    String json = tree(condition.getCondition(), 0);
                    if (json != null) System.out.println("G\t" + n + "\t" + end + "\t" + json);
                }
                return super.visitIf(condition, unused);
            }
        }.scan(root, null);
    }

    public static void main(String[] args) throws IOException {
        BufferedReader reader = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        List<Source> files = new ArrayList<>();
        String name;
        while ((name = reader.readLine()) != null) {
            byte[] text = Base64.getDecoder().decode(reader.readLine());
            files.add(new Source(files.size(), name, new String(text, StandardCharsets.UTF_8)));
        }
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        try (StandardJavaFileManager fm = compiler.getStandardFileManager(null, null, StandardCharsets.UTF_8)) {
            // Neither implicit sources nor processors, dependencies, plugins or build scripts from the checkout.
            fm.setLocation(StandardLocation.CLASS_PATH, List.of());
            fm.setLocation(StandardLocation.SOURCE_PATH, List.of());
            DiagnosticCollector<JavaFileObject> issues = new DiagnosticCollector<>();
            JavacTask task = (JavacTask)compiler.getTask(null, fm, issues,
                    List.of("-proc:none", "-implicit:none"), null, files);
            InvestigatorJavac analyzer = new InvestigatorJavac(task,
                    Integer.parseInt(args[0]), Integer.parseInt(args[1]));
            analyzer.inspect(issues);
            long errors = issues.getDiagnostics().stream().filter(d -> d.getKind() == Diagnostic.Kind.ERROR).count();
            System.out.println("S\t" + errors);
        }
    }
}
