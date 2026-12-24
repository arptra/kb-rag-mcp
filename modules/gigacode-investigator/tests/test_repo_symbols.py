"""Language coverage for lexical Git navigation. No worker executes the scanned files."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from investigator.repo_symbols import extract


class Symbols(unittest.TestCase):
    def rows(self, path, text):
        result = list(extract(path, text))
        for name, kind, n, owner, scope in result:
            self.assertIn(kind, {"type", "method", "call", "extends", "ref", "route", "sql"})
            self.assertGreaterEqual(n, 1)
            self.assertLessEqual(n, text.count("\n") + 1)
            self.assertNotIn("\n", name + owner + scope)
        return result

    def test_java_inheritance_annotated_listener_nested_calls_and_overloads(self):
        rows = self.rows(
            "src/Payment.java",
            """package bank;
interface Posting<T> extends Handler { Decision post(T value); }
@Service("postingService")
class PostingImpl extends bank.Base<Amount>
        implements Posting<Amount>, Retryable {
    private final Ledger ledger;
    @KafkaListener(
       topics = {"payment.post", "payment.retry"}, groupId = "private-group")
    public Decision post(
           @Payload Amount value) {
        // neverCalled(fake)
        String example = "otherMethod()";
        /* executeBadly();
           this.shouldNotRun(); */
        if (allowed(value)) ledger.write(normalize(value));
        return summarize();
    }
    public Decision post(long amount) { return post(new Amount(amount)); }
    class Inner { int apply() { return handleInner(); } }
    void flush() { doFlush(); }
}
""",
        )
        self.assertIn(("Posting", "type", 2, "Posting", ""), rows)
        self.assertIn(("Handler", "extends", 2, "Posting", ""), rows)
        self.assertIn(("Base", "extends", 4, "PostingImpl", ""), rows)
        self.assertIn(("Retryable", "extends", 5, "PostingImpl", ""), rows)
        self.assertIn(("Posting", "extends", 5, "PostingImpl", ""), rows)
        self.assertIn(("postingService", "ref", 3, "PostingImpl", ""), rows)
        self.assertIn(("Ledger", "ref", 6, "PostingImpl", ""), rows)
        self.assertIn(("payment.retry", "route", 8, "PostingImpl", "post"), rows)
        self.assertEqual([x[2] for x in rows if x[:2] == ("post", "method")], [2, 9, 18])
        self.assertEqual(
            [v[0] for v in rows if v[1] == "call" and v[4] == "post"],
            ["allowed", "write", "normalize", "summarize", "post", "Amount"],
        )
        self.assertIn(("handleInner", "call", 19, "Inner", "apply"), rows)
        self.assertIn(("doFlush", "call", 20, "PostingImpl", "flush"), rows)
        self.assertNotIn("private-group", str(rows))

    def test_long_source_no_first_page_limit_and_single_line_calls_preserved(self):
        count = 30000
        text = (
            "class Source { void apply() {\n"
            + "  policy.charge(item);\n" * count
            + "   checkFinal(); publish(); archive(); } }"
        )
        stream = iter(extract("Source.java", text))
        self.assertEqual(next(stream), ("Source", "type", 1, "Source", ""))
        self.assertEqual(next(stream), ("apply", "method", 1, "Source", "apply"))
        for idx in range(count):
            self.assertEqual(next(stream), ("charge", "call", idx + 2, "Source", "apply"))
        self.assertEqual(
            list(stream),
            [
                (name, "call", count + 2, "Source", "apply")
                for name in ("checkFinal", "publish", "archive")
            ],
        )

    def test_kotlin_annotations_routes_and_multiline_methods(self):
        rows = self.rows(
            "Loans.kt",
            """@RestController
@RequestMapping("/v2")
class LoanApi(private val repo: LoanRepo) : Base(), Handler {
  @PostMapping(
      path = "/loans/{id}", produces = ["application/json"])
  override fun
  submit(
      amount: Long)
  {
      repo.post(amount)
  }
  fun retry() = submit(readAmount())
}
""",
        )
        self.assertIn(("/v2", "route", 2, "LoanApi", ""), rows)
        self.assertIn(("/loans/{id}", "route", 5, "LoanApi", "submit"), rows)
        self.assertNotIn("application/json", str(rows))
        self.assertIn(("Handler", "extends", 3, "LoanApi", ""), rows)
        self.assertIn(("submit", "method", 7, "LoanApi", "submit"), rows)
        self.assertIn(("post", "call", 10, "LoanApi", "submit"), rows)
        self.assertIn(("readAmount", "call", 12, "LoanApi", "retry"), rows)

    def test_python_nested_and_async_functions_comments_and_sql(self):
        rows = self.rows(
            "svc.py",
            """class Web(bank.Api):
    @router.post("/loans/{id}")
    async def save(self, item):
        def parse():
            return build(item)
        # dontFollow()
        sample = "sendFake()"
        return await ledger.write(parse())

def get_account():
    return db.execute("SELECT a FROM bank.accounts WHERE name='private-name'")
""",
        )
        self.assertIn(("Api", "extends", 1, "Web", ""), rows)
        self.assertIn(("/loans/{id}", "route", 2, "Web", "save"), rows)
        self.assertIn(("build", "call", 5, "Web", "parse"), rows)
        self.assertIn(("write", "call", 8, "Web", "save"), rows)
        self.assertIn(("parse", "call", 8, "Web", "save"), rows)
        self.assertIn(("accounts", "sql", 11, "", "get_account"), rows)
        self.assertNotRegex(str(rows), "dontFollow|sendFake|private-name")

    def test_spring_xml_and_mybatis_context(self):
        spring = self.rows(
            "context.xml",
            """<beans>
<bean id="loanWorker"
      class="ru.bank.LoanHandler">
   <property name="ledger" ref="ledgerBean"/>
   <property name="password" value="never-copy-this"/>
</bean>
<jms:listener destination="loan.created" ref="loanWorker" method="accept"/>
</beans>""",
        )
        self.assertIn(("LoanHandler", "ref", 3, "LoanHandler", ""), spring)
        self.assertIn(("ledgerBean", "ref", 4, "LoanHandler", ""), spring)
        self.assertIn(("loan.created", "route", 7, "", ""), spring)
        self.assertIn(("accept", "call", 7, "", ""), spring)
        self.assertNotIn("never-copy-this", str(spring))
        mapper = self.rows(
            "LoanMapper.xml",
            """<!DOCTYPE mapper SYSTEM "file:///no-external-entity">
<mapper namespace="ru.bank.LoanMapper">
  <!-- <select id="danger">select * from hidden</select> -->
  <select id="load" resultType="bank.Loan">
      SELECT a FROM bank.loan_payment l
      <if test="includeAttempts">
       <![CDATA[ JOIN attempts a ON a.id = l.id ]]>
      </if>
  </select>
  <update id="updateStatus">UPDATE bank.loan_payment SET status = #{s}</update>
</mapper>""",
        )
        self.assertIn(("load", "method", 4, "LoanMapper", "load"), mapper)
        self.assertIn(("Loan", "ref", 4, "LoanMapper", "load"), mapper)
        self.assertIn(("loan_payment", "sql", 5, "LoanMapper", "load"), mapper)
        self.assertIn(("attempts", "sql", 7, "LoanMapper", "load"), mapper)
        self.assertIn(("loan_payment", "sql", 10, "LoanMapper", "updateStatus"), mapper)
        self.assertNotRegex(str(mapper), "danger|hidden|external-entity")

    def test_configuration_route_aliases_and_secret_filter(self):
        text = '@KafkaListener(topics = "' + "$" + '{loan.topic:private-default}") void handle() {}'
        rows = self.rows("Handler.java", text)
        self.assertIn(("loan.topic", "route", 1, "", "handle"), rows)
        self.assertNotIn("private-default", str(rows))
        rows = self.rows(
            "application.yml",
            "loan:\n  topic: loan.created\n  password: sender.key\n  handler: bank.LoanListener",
        )
        self.assertIn(("loan.topic", "route", 2, "", ""), rows)
        self.assertIn(("loan.created", "route", 2, "", ""), rows)
        self.assertIn(("LoanListener", "ref", 4, "", ""), rows)
        self.assertNotIn("sender.key", str(rows))
        self.assertEqual(
            self.rows("s.json", '{"topic":"payments", "credential":"sensitive"}'),
            [("payments", "route", 1, "", "")],
        )
        self.assertEqual(
            self.rows(
                "s.properties",
                "password.topic=x\nqueue=https://user:code@host\nchannel=123456789\npath=/api?k=unknown\n",
            ),
            [],
        )
        self.assertEqual(self.rows("a.log", "secret.handler=Worker"), [])

    def test_sql_comments_and_literals_are_not_graph_edges(self):
        text = """-- JOIN secret_join
SELECT 'from not_a_table' FROM bank."loans"
JOIN ledger l ON l.id = 4; /* FROM secret_table */
INSERT INTO archive (id) VALUES (42);
"""
        self.assertEqual(
            self.rows("charge.sql", text),
            [
                ("loans", "sql", 2, "", ""),
                ("ledger", "sql", 3, "", ""),
                ("archive", "sql", 4, "", ""),
            ],
        )
        query = self.rows(
            "Ledger.java",
            '''interface Ledger {
  @Query("""
      SELECT * FROM bank.ledger l
      WHERE l.status='private-value'
      """)
  Entry findOne();
}''',
        )
        self.assertIn(("ledger", "sql", 3, "Ledger", "findOne"), query)
        self.assertNotIn("private-value", str(query))

    def test_dense_generated_python_preserves_the_tail_and_scopes(self):
        text = (
            "x=1;" * 55_000
            + "\nclass Handler(Api):\n    @router.post('/loan')\n    def submit(self):\n        # skip_call()\n        return accept(check())\n\ndef event(): publish()\n"
        )
        rows = list(extract("dense.py", text))
        self.assertIn(("Api", "extends", 2, "Handler", ""), rows)
        self.assertIn(("/loan", "route", 3, "Handler", "submit"), rows)
        self.assertIn(("check", "call", 6, "Handler", "submit"), rows)
        self.assertIn(("publish", "call", 8, "", "event"), rows)
        self.assertNotIn("skip_call", str(rows))

    def test_other_languages(self):
        for ext, src in {
            "go": "type Service struct {}\nfunc (s *Service) save(){ tx.validate() }",
            "rs": "struct Service; impl Handler for Service { fn save(&self) { tx.validate(); } }",
            "ts": "class Service extends Handler { save(item: Entry) { tx.validate(item); } }",
            "cs": "class Service : Handler { public void save() { tx.validate(); } }",
            "scala": "class Service extends Handler { def save() = { tx.validate() } }",
            "js": "class Service { save() { tx.validate(); } }",
        }.items():
            with self.subTest(ext=ext):
                rows = self.rows("src." + ext, src)
                self.assertIn(("validate", "call", src.count("\n") + 1, "Service", "save"), rows)
