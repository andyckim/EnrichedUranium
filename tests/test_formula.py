"""Unit tests for the formula parser/evaluator.

Run: python -m pytest tests/ -v
     python -m unittest tests.test_formula -v
"""

import unittest

from quopilot.rules.formula import evaluate, parse_formula


def run(formula, record=None, is_new=True, field_types=None):
    rec = dict(record or {})
    if field_types is not None:
        rec['_field_types'] = field_types
    return evaluate(parse_formula(formula), rec, is_new)


class OperatorTests(unittest.TestCase):
    def test_arithmetic_precedence(self):
        self.assertEqual(run('2 + 3 * 4'), 14)

    def test_exponent(self):
        self.assertEqual(run('2 ^ 3'), 8)

    def test_exponent_right_associative(self):
        self.assertEqual(run('2 ^ 3 ^ 2'), 512)

    def test_double_equals_equality(self):
        self.assertTrue(run('5 == 5'))
        self.assertFalse(run('5 == 6'))

    def test_single_equals_equality(self):
        self.assertTrue(run('5 = 5'))

    def test_bang_equals_and_diamond(self):
        self.assertTrue(run('5 != 6'))
        self.assertTrue(run('5 <> 6'))

    def test_string_concat(self):
        self.assertEqual(run('"hello" & " " & "world"'), 'hello world')


class MathFunctionTests(unittest.TestCase):
    def test_abs(self):
        self.assertEqual(run('ABS(-7)'), 7)

    def test_ceiling(self):
        self.assertEqual(run('CEILING(2.1)'), 3)

    def test_floor(self):
        self.assertEqual(run('FLOOR(2.9)'), 2)

    def test_round(self):
        self.assertEqual(run('ROUND(2.345, 2)'), 2.35)

    def test_mod(self):
        self.assertEqual(run('MOD(10, 3)'), 1)

    def test_sqrt(self):
        self.assertEqual(run('SQRT(16)'), 4.0)

    def test_max(self):
        self.assertEqual(run('MAX(1, 5, 3)'), 5)

    def test_min(self):
        self.assertEqual(run('MIN(1, 5, 3)'), 1)

    def test_trunc(self):
        self.assertEqual(run('TRUNC(3.7)'), 3.0)

    def test_value(self):
        self.assertEqual(run('VALUE("42")'), 42)


class DateFunctionTests(unittest.TestCase):
    """SF date functions: YEAR/MONTH/DAY/WEEKDAY/DATEVALUE/DATETIMEVALUE/
    DATE/ADDMONTHS/NOW/TODAY/HOUR/MINUTE/SECOND. Found as gaps via the
    conformance sweep — rules using these silently didn't fire in quopilot."""

    def test_year_iso(self):
        self.assertEqual(run('YEAR(d)', {'d': '2026-05-24'}), 2026)

    def test_year_us_display(self):
        self.assertEqual(run('YEAR(d)', {'d': '5/24/2026'}), 2026)

    def test_year_blank_is_none(self):
        # SF: YEAR(blank date) returns null/blank.
        self.assertIsNone(run('YEAR(d)', {'d': None}))

    def test_month(self):
        self.assertEqual(run('MONTH(d)', {'d': '2026-05-24'}), 5)

    def test_day(self):
        self.assertEqual(run('DAY(d)', {'d': '2026-05-24'}), 24)

    def test_weekday_sunday_is_1(self):
        # 2026-05-24 is a Sunday. SF WEEKDAY: Sun=1, Mon=2, ..., Sat=7.
        self.assertEqual(run('WEEKDAY(d)', {'d': '2026-05-24'}), 1)

    def test_weekday_monday_is_2(self):
        self.assertEqual(run('WEEKDAY(d)', {'d': '2026-05-25'}), 2)

    def test_weekday_saturday_is_7(self):
        self.assertEqual(run('WEEKDAY(d)', {'d': '2026-05-30'}), 7)

    def test_date_construct(self):
        r = run('DATE(2026, 5, 24)')
        self.assertEqual((r.year, r.month, r.day), (2026, 5, 24))

    def test_datevalue_from_text(self):
        r = run('DATEVALUE("2026-05-24")')
        self.assertEqual((r.year, r.month, r.day), (2026, 5, 24))

    def test_datevalue_from_datetime(self):
        # Strips the time portion off a datetime.
        r = run('DATEVALUE(d)', {'d': '2026-05-24T10:30:00Z'})
        self.assertEqual((r.year, r.month, r.day), (2026, 5, 24))

    def test_datetimevalue_from_text(self):
        r = run('DATETIMEVALUE("2026-05-24 10:30:00")')
        self.assertEqual((r.year, r.month, r.day, r.hour, r.minute), (2026, 5, 24, 10, 30))

    def test_addmonths_forward(self):
        r = run('ADDMONTHS(d, 3)', {'d': '2026-11-24'})
        self.assertEqual((r.year, r.month, r.day), (2027, 2, 24))

    def test_addmonths_negative(self):
        r = run('ADDMONTHS(d, -3)', {'d': '2026-02-24'})
        self.assertEqual((r.year, r.month, r.day), (2025, 11, 24))

    def test_addmonths_end_of_month(self):
        # SF: ADDMONTHS clips to the last day of the target month if the source
        # date doesn't exist there. Jan 31 + 1 month = Feb 28 (or 29 in a leap).
        r = run('ADDMONTHS(d, 1)', {'d': '2026-01-31'})
        self.assertEqual((r.year, r.month, r.day), (2026, 2, 28))

    def test_addmonths_leap_day_promotes_to_eom(self):
        # SF promotes last-day-of-source-month to last-day-of-target-month.
        # Feb 29 (leap, last day of Feb) + 1 month → Mar 31 (last day of Mar),
        # NOT Mar 29. Surfaced by the conformance sweep against the live org.
        r = run('ADDMONTHS(d, 1)', {'d': '2024-02-29'})
        self.assertEqual((r.year, r.month, r.day), (2024, 3, 31))

    def test_today_returns_today(self):
        from datetime import date
        r = run('TODAY()')
        today = date.today()
        self.assertEqual((r.year, r.month, r.day), (today.year, today.month, today.day))

    def test_now_returns_current_time(self):
        from datetime import datetime
        before = datetime.now()
        r = run('NOW()')
        after = datetime.now()
        self.assertGreaterEqual(r, before)
        self.assertLessEqual(r, after)

    def test_hour_minute_second(self):
        rec = {'d': '2026-05-24T10:30:45Z'}
        self.assertEqual(run('HOUR(d)', rec), 10)
        self.assertEqual(run('MINUTE(d)', rec), 30)
        self.assertEqual(run('SECOND(d)', rec), 45)

    def test_year_in_comparison(self):
        # The date function's result must flow into the rest of the evaluator
        # cleanly (numeric comparison here).
        self.assertTrue(run('YEAR(d) > 2025', {'d': '2026-05-24'}))
        self.assertFalse(run('YEAR(d) > 2025', {'d': '2025-05-24'}))


class DateComparisonTests(unittest.TestCase):
    """Date/datetime fields compare chronologically. Found via per-rule replay:
    `End_Date_Before_Start_Date` (EndDate < StartDate) fired in SF but quopilot
    missed it — date strings don't parse as numbers, so the comparison silently
    returned False. Now the comparison operators try a date path."""

    def test_iso_date_less_than(self):
        self.assertTrue(run('SBQQ__EndDate__c < SBQQ__StartDate__c',
                            {'SBQQ__EndDate__c': '2026-01-01', 'SBQQ__StartDate__c': '2026-06-01'}))

    def test_iso_date_not_less_than(self):
        self.assertFalse(run('SBQQ__EndDate__c < SBQQ__StartDate__c',
                             {'SBQQ__EndDate__c': '2026-06-01', 'SBQQ__StartDate__c': '2026-01-01'}))

    def test_iso_date_gte(self):
        self.assertTrue(run('SBQQ__EndDate__c >= SBQQ__StartDate__c',
                            {'SBQQ__EndDate__c': '2026-12-01', 'SBQQ__StartDate__c': '2026-01-01'}))

    def test_us_display_date_comparison(self):
        # DOM-scraped display format.
        self.assertTrue(run('a < b', {'a': '1/1/2026', 'b': '6/1/2026'}))

    def test_datetime_comparison(self):
        self.assertTrue(run('a < b', {'a': '2026-01-15T10:30:00Z', 'b': '2026-01-15T18:00:00Z'}))

    def test_blank_date_comparison_is_false(self):
        # A blank operand makes the comparison false (SF blank semantics).
        self.assertFalse(run('a < b', {'a': None, 'b': '2026-06-01'}))

    def test_numbers_still_compare_numerically(self):
        # The date path must not disturb numeric comparison.
        self.assertTrue(run('a < b', {'a': 3, 'b': 5}))
        self.assertFalse(run('a < b', {'a': 5, 'b': 3}))


class PercentFieldTests(unittest.TestCase):
    """SF evaluates percent fields as their decimal value (a 55% field is 0.55 in
    a formula). Found via per-rule replay: TAN(RenewalUpliftRate) fired in SF
    only when the field was scaled by /100. quopilot now scales percent-typed
    fields at read time."""

    def test_percent_scaled_in_comparison(self):
        # 55% field, rule 'discount > 0.5' (i.e. >50%) → 0.55 > 0.5 → True.
        self.assertTrue(run('SBQQ__Discount__c > 0.5',
                            {'SBQQ__Discount__c': 55},
                            field_types={'SBQQ__Discount__c': 'percent'}))
        self.assertFalse(run('SBQQ__Discount__c > 0.5',
                             {'SBQQ__Discount__c': 40},
                             field_types={'SBQQ__Discount__c': 'percent'}))

    def test_percent_scaled_from_display_string(self):
        # DOM-scraped "55.00%" → 55 (% stripped) → 0.55 (scaled).
        self.assertTrue(run('SBQQ__Discount__c >= 0.55',
                            {'SBQQ__Discount__c': '55.00%'},
                            field_types={'SBQQ__Discount__c': 'percent'}))

    def test_non_percent_field_not_scaled(self):
        # A plain number field is unaffected by the percent path.
        self.assertTrue(run('SBQQ__RenewalTerm__c > 50',
                            {'SBQQ__RenewalTerm__c': 55},
                            field_types={'SBQQ__RenewalTerm__c': 'double'}))

    def test_percent_without_field_types_unscaled(self):
        # No type metadata → can't know it's percent → unscaled (graceful).
        self.assertTrue(run('x > 50', {'x': 55}))


class StringEscapeTests(unittest.TestCase):
    r"""SF string literals unescape \" \' \\ . Found via per-rule replay: a rule
    CONTAINS(Notes, "\"verbatim\"") must match a field holding the real value
    "verbatim" (with quotes, no backslashes), like SF does."""

    def test_escaped_quote_literal_unescaped(self):
        # The literal "\"verbatim\"" is the string: "verbatim"
        self.assertEqual(run(r'"\"verbatim\""'), '"verbatim"')

    def test_contains_with_escaped_quote_literal(self):
        # SF fires when Notes contains the real "verbatim"; quopilot must too.
        formula = r'CONTAINS(SBQQ__Notes__c, "\"verbatim\"")'
        self.assertTrue(run(formula, {'SBQQ__Notes__c': 'see the "verbatim" clause'}))
        self.assertFalse(run(formula, {'SBQQ__Notes__c': 'no quoted token here'}))

    def test_escaped_backslash_literal(self):
        self.assertEqual(run(r'"a\\b"'), 'a\\b')

    def test_escaped_single_quote_literal(self):
        self.assertEqual(run(r"""'it\'s'"""), "it's")


class TextFunctionTests(unittest.TestCase):
    def test_left(self):
        self.assertEqual(run('LEFT("hello", 3)'), 'hel')

    def test_right(self):
        self.assertEqual(run('RIGHT("hello", 3)'), 'llo')

    def test_mid(self):
        self.assertEqual(run('MID("hello", 2, 3)'), 'ell')

    def test_trim(self):
        self.assertEqual(run('TRIM("  hi  ")'), 'hi')

    def test_upper(self):
        self.assertEqual(run('UPPER("abc")'), 'ABC')

    def test_lower(self):
        self.assertEqual(run('LOWER("ABC")'), 'abc')

    def test_substitute(self):
        self.assertEqual(run('SUBSTITUTE("a-b-c", "-", "_")'), 'a_b_c')

    def test_find(self):
        self.assertEqual(run('FIND("lo", "hello")'), 4)

    def test_isnumber_true(self):
        self.assertTrue(run('ISNUMBER("12.5")'))

    def test_isnumber_false(self):
        self.assertFalse(run('ISNUMBER("abc")'))

    def test_rpad(self):
        self.assertEqual(run('RPAD("x", 3, "-")'), 'x--')

    def test_lpad(self):
        self.assertEqual(run('LPAD("x", 3, "-")'), '--x')

    def test_reverse(self):
        self.assertEqual(run('REVERSE("abc")'), 'cba')

    def test_br(self):
        self.assertEqual(run('BR()'), '\n')

    def test_includes_true(self):
        self.assertTrue(run('INCLUDES(Tags__c, "green")', {'Tags__c': 'red;green;blue'}))

    def test_includes_false(self):
        self.assertFalse(run('INCLUDES(Tags__c, "yellow")', {'Tags__c': 'red;green;blue'}))


class LogicalFunctionTests(unittest.TestCase):
    def test_and(self):
        self.assertFalse(run('AND(TRUE, TRUE, FALSE)'))

    def test_or(self):
        self.assertTrue(run('OR(FALSE, FALSE, TRUE)'))

    def test_if(self):
        self.assertEqual(run('IF(TRUE, 1, 2)'), 1)

    def test_ischanged(self):
        record = {'Rating': 'Hot', '_prior': {'Rating': 'Warm'}}
        self.assertTrue(run('ISCHANGED(Rating)', record))

    def test_priorvalue(self):
        record = {'Rating': 'Hot', '_prior': {'Rating': 'Warm'}}
        self.assertEqual(run('PRIORVALUE(Rating)', record), 'Warm')


class NullSemanticsTests(unittest.TestCase):
    """Regression tests for Salesforce null/empty divergences in text functions.
    See Comprehensive_Quote_Stress_Test investigation, May 2026."""

    def test_nullvalue_does_not_substitute_empty_string(self):
        # SF NULLVALUE only substitutes strict null, NOT empty string.
        # (BLANKVALUE is the one that treats both as missing.)
        self.assertEqual(
            run('NULLVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': ''}),
            ''
        )
        self.assertEqual(
            run('NULLVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': None}),
            'US'
        )

    def test_blankvalue_substitutes_both_null_and_empty(self):
        self.assertEqual(
            run('BLANKVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': ''}),
            'US'
        )
        self.assertEqual(
            run('BLANKVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': None}),
            'US'
        )

    def test_ship_to_country_branch_fires_on_empty_string(self):
        # The exact branch from Comprehensive_Quote_Stress_Test that SF fires
        # but quopilot used to miss when Ship to Country was emptied.
        formula = 'MID(NULLVALUE(SBQQ__ShippingCountry__c, "US"), 1, 2) <> "US"'
        self.assertTrue(run(formula, {'SBQQ__ShippingCountry__c': ''}))
        self.assertFalse(run(formula, {'SBQQ__ShippingCountry__c': 'US'}))

    def test_text_functions_propagate_null(self):
        # RPAD/LPAD/REVERSE return null when input is null, matching SF.
        self.assertIsNone(run('RPAD(SBQQ__BillingCity__c, 20, ".")',
                              {'SBQQ__BillingCity__c': None}))
        self.assertIsNone(run('LPAD(SBQQ__BillingCity__c, 30, "*")',
                              {'SBQQ__BillingCity__c': None}))
        self.assertIsNone(run('REVERSE(SBQQ__BillingCity__c)',
                              {'SBQQ__BillingCity__c': None}))

    def test_text_equality_treats_null_and_empty_as_equivalent(self):
        # SF text comparison: null == "" is true.
        self.assertTrue(run('SBQQ__BillingCity__c = ""',
                            {'SBQQ__BillingCity__c': None}))
        self.assertTrue(run('"" = SBQQ__BillingCity__c',
                            {'SBQQ__BillingCity__c': None}))

    def test_bill_to_city_branch_fires_on_empty(self):
        # The exact Comprehensive_Quote_Stress_Test branch — combines null
        # propagation through nested text functions + null/empty equality.
        formula = 'REVERSE(LPAD(RPAD(SBQQ__BillingCity__c, 20, "."), 30, "*")) == ""'
        self.assertTrue(run(formula, {'SBQQ__BillingCity__c': None}))
        # Sanity: a real city does NOT fire the branch (string is 30 chars).
        self.assertFalse(run(formula, {'SBQQ__BillingCity__c': 'San Diego'}))


class TypeAwareNullValueTests(unittest.TestCase):
    """Salesforce docs: NULLVALUE doesn't substitute for text fields because
    "text fields are never null in SF formulas." Numeric/date fields ARE
    nullable and DO substitute. The evaluator achieves this by consulting
    field_types (stashed on record['_field_types']) when NULLVALUE's first
    arg is a FieldRef.

    Critically, this design keeps the existing null-propagation in
    RPAD/LPAD/REVERSE working — text fields still arrive as None to those
    functions, so the Bill To City branch still fires. Both the Ship To
    Country and Bill To City scenarios from Comprehensive_Quote_Stress_Test
    now succeed simultaneously.
    """

    # ── NULLVALUE behaves like before when types are unknown ──

    def test_nullvalue_substitutes_strict_none_without_types(self):
        # No field_types map → fallback behavior: substitute on None only.
        self.assertEqual(run('NULLVALUE(field, "default")', {'field': None}), 'default')

    def test_nullvalue_substitutes_strict_none_for_numeric_field(self):
        # Numeric fields keep substitute-on-None semantics.
        self.assertEqual(
            run('NULLVALUE(SBQQ__Discount__c, 0)',
                {'SBQQ__Discount__c': None},
                field_types={'SBQQ__Discount__c': 'double'}),
            0,
        )

    def test_nullvalue_substitutes_strict_none_for_date_field(self):
        self.assertEqual(
            run('NULLVALUE(SBQQ__ExpirationDate__c, "2099-01-01")',
                {'SBQQ__ExpirationDate__c': None},
                field_types={'SBQQ__ExpirationDate__c': 'date'}),
            "2099-01-01",
        )

    # ── NULLVALUE is a no-op for text fields ──

    def test_nullvalue_does_not_substitute_text_field_with_none(self):
        # SF: NULLVALUE(text=null, default) returns null (no substitution)
        # because text fields are never null per the formula engine.
        self.assertEqual(
            run('NULLVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': None},
                field_types={'SBQQ__ShippingCountry__c': 'string'}),
            "",
        )

    def test_nullvalue_does_not_substitute_text_field_with_empty(self):
        self.assertEqual(
            run('NULLVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': ''},
                field_types={'SBQQ__ShippingCountry__c': 'string'}),
            "",
        )

    def test_nullvalue_passes_through_text_field_with_value(self):
        self.assertEqual(
            run('NULLVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': 'CA'},
                field_types={'SBQQ__ShippingCountry__c': 'string'}),
            'CA',
        )

    def test_nullvalue_text_no_op_works_for_all_text_types(self):
        for sf_type in ('string', 'textarea', 'picklist', 'multipicklist',
                        'email', 'phone', 'url', 'encryptedstring'):
            self.assertEqual(
                run('NULLVALUE(field, "fallback")',
                    {'field': None},
                    field_types={'field': sf_type}),
                "",
                msg=f"NULLVALUE should no-op for {sf_type}",
            )

    # ── End-to-end: both stress-test branches fire simultaneously ──

    def test_ship_to_country_branch_fires_with_type_aware_nullvalue(self):
        formula = 'MID(NULLVALUE(SBQQ__ShippingCountry__c, "US"), 1, 2) <> "US"'
        self.assertTrue(run(
            formula,
            {'SBQQ__ShippingCountry__c': None},
            field_types={'SBQQ__ShippingCountry__c': 'string'},
        ))

    def test_bill_to_city_branch_fires_with_type_aware_nullvalue(self):
        # Bill To City uses RPAD/LPAD/REVERSE chain — null propagation via
        # the earlier fix. Stays correct because we no longer coerce text
        # nulls at ingress; NULLVALUE's type-awareness handles the divergent
        # Ship To Country case in isolation.
        formula = 'REVERSE(LPAD(RPAD(SBQQ__BillingCity__c, 20, "."), 30, "*")) == ""'
        self.assertTrue(run(
            formula,
            {'SBQQ__BillingCity__c': None},
            field_types={'SBQQ__BillingCity__c': 'string'},
        ))
        # Sanity: a real city does NOT fire.
        self.assertFalse(run(
            formula,
            {'SBQQ__BillingCity__c': 'San Diego'},
            field_types={'SBQQ__BillingCity__c': 'string'},
        ))

    def test_both_branches_fire_in_same_record(self):
        # The whole point: both rules from the stress test fire together
        # when both fields are emptied. Single record, two branches.
        record = {
            'SBQQ__ShippingCountry__c': None,
            'SBQQ__BillingCity__c': None,
        }
        field_types = {
            'SBQQ__ShippingCountry__c': 'string',
            'SBQQ__BillingCity__c': 'string',
        }
        ship_branch = 'MID(NULLVALUE(SBQQ__ShippingCountry__c, "US"), 1, 2) <> "US"'
        city_branch = 'REVERSE(LPAD(RPAD(SBQQ__BillingCity__c, 20, "."), 30, "*")) == ""'
        self.assertTrue(run(ship_branch, record, field_types=field_types))
        self.assertTrue(run(city_branch, record, field_types=field_types))


if __name__ == '__main__':
    unittest.main()


class SweepFindings_2026_05_25_0754(unittest.TestCase):
    """Auto-generated from sweep 2026-05-25-0754. Each test asserts quopilot
    matches Salesforce's observed evaluation. Failing-first — turns green
    when the formula.py fix lands. Review before committing; some may be
    SF quirks worth @unittest.skip rather than fixing."""

    def test_TEXT_0_0001(self):
        # SF returned '.0001'; quopilot returned '0.0001'
        result = run("TEXT(NumberField__c)", {'NumberField__c': 0.0001})
        self.assertEqual(result, '.0001')

    def test_MAX_None(self):
        # SF returned None; quopilot returned 5
        result = run("MAX(NumberField__c, 5)", {'NumberField__c': None})
        self.assertEqual(result, None)

    def test_MIN_None(self):
        # SF returned None; quopilot returned 5
        result = run("MIN(NumberField__c, 5)", {'NumberField__c': None})
        self.assertEqual(result, None)

    def test_OP_LT_NUM_None(self):
        # SF returned False; quopilot returned True
        result = run("NumberField__c < 5", {'NumberField__c': None})
        self.assertEqual(result, False)

    def test_OP_ADD_None(self):
        # SF returned None; quopilot returned 1
        result = run("NumberField__c + 1", {'NumberField__c': None})
        self.assertEqual(result, None)

    def test_OP_SUB_None(self):
        # SF returned None; quopilot returned -1
        result = run("NumberField__c - 1", {'NumberField__c': None})
        self.assertEqual(result, None)

    def test_OP_MUL_None(self):
        # SF returned None; quopilot returned 0
        result = run("NumberField__c * 2", {'NumberField__c': None})
        self.assertEqual(result, None)

    def test_OP_DIV_None(self):
        # SF returned None; quopilot returned 0.0
        result = run("NumberField__c / 2", {'NumberField__c': None})
        self.assertEqual(result, None)

    def test_OP_POW_None(self):
        # SF returned None; quopilot returned 0
        result = run("NumberField__c ^ 2", {'NumberField__c': None})
        self.assertEqual(result, None)

    def test_ISNULL_(self):
        # SF returned False; quopilot returned True
        # field_types mirrors production (_prepare_evaluation_context always
        # stashes them) so the type-aware ISNULL path activates.
        result = run("ISNULL(TextField__c)", {'TextField__c': ''},
                     field_types={'TextField__c': 'string'})
        self.assertEqual(result, False)

    def test_LPAD_(self):
        # SF returned None; quopilot returned '**********'
        result = run("LPAD(TextField__c, 10, \"*\")", {'TextField__c': ''})
        self.assertEqual(result, None)

    def test_RPAD_(self):
        # SF returned None; quopilot returned '..........'
        result = run("RPAD(TextField__c, 10, \".\")", {'TextField__c': ''})
        self.assertEqual(result, None)

    # The next three are ORACLE ARTIFACTS, not quopilot bugs. SF *formula
    # fields* trim leading/trailing whitespace from their text output, but
    # validation-rule formulas do not — so quopilot's untrimmed result is
    # arguably the correct validation-rule behavior. Asserting the trimmed SF
    # value would drive a wrong fix (making quopilot trim text output). Kept
    # for visibility but skipped; revisit only if a real rule depends on it.
    @unittest.skip("oracle artifact: SF formula-field text-output trimming, not validation-rule behavior")
    def test_LEFT_a_b(self):
        # SF returned 'a'; quopilot returned 'a '
        result = run("LEFT(TextField__c, 2)", {'TextField__c': 'a b'})
        self.assertEqual(result, 'a')

    @unittest.skip("oracle artifact: SF formula-field text-output trimming, not validation-rule behavior")
    def test_RIGHT_a_b(self):
        # SF returned 'b'; quopilot returned ' b'
        result = run("RIGHT(TextField__c, 2)", {'TextField__c': 'a b'})
        self.assertEqual(result, 'b')

    @unittest.skip("oracle artifact: SF formula-field text-output trimming, not validation-rule behavior")
    def test_MID_a_b(self):
        # SF returned 'b'; quopilot returned ' b'
        result = run("MID(TextField__c, 2, 3)", {'TextField__c': 'a b'})
        self.assertEqual(result, 'b')

    def test_ISNULL_None(self):
        # SF returned False; quopilot returned True
        # field_types mirrors production so the type-aware ISNULL path activates.
        result = run("ISNULL(TextField__c)", {'TextField__c': None},
                     field_types={'TextField__c': 'string'})
        self.assertEqual(result, False)


class ReplayFindings_2026_05_26_0129(unittest.TestCase):
    """Auto-generated from per-rule replay 2026-05-26-0129. Each asserts
    quopilot's fired/not-fired verdict for a rule matches Salesforce's
    observed verdict on a record. Failing-first — turns green when the
    formula.py fix lands. Review before committing."""

    def test_replay_Comprehensive_Quote_Stress_Test_1(self):
        # Percent-scaling fix landed: RenewalUpliftRate 1.1 scales to 0.011, so
        # TAN(0.011) < ACOS(0) and quopilot no longer fires — matching SF.
        # SF fired []; quopilot fired ['Comprehensive_Quote_Stress_Test'] (false_positive)
        # after={'SBQQ__RenewalUpliftRate__c': 1.1} before={}
        record = {'ApprovalStatus__c': None, 'ReferralCode__c': None, 'SBQQ__BillingCity__c': 'San Diego', 'SBQQ__BillingFrequency__c': None, 'SBQQ__BillingName__c': 'Acme', 'SBQQ__BillingPostalCode__c': None, 'SBQQ__BillingStreet__c': None, 'SBQQ__EndDate__c': None, 'SBQQ__Introduction__c': None, 'SBQQ__Key__c': 'QATESTKEY01', 'SBQQ__MasterContract__c': None, 'SBQQ__MasterEvergreenContract__c': None, 'SBQQ__Notes__c': None, 'SBQQ__PaymentTerms__c': 'Net 30', 'SBQQ__Primary__c': True, 'SBQQ__RenewalTerm__c': None, 'SBQQ__RenewalUpliftRate__c': 1.1, 'SBQQ__ShippingCountry__c': 'US', 'SBQQ__ShippingName__c': 'Acme', 'SBQQ__ShippingStreet__c': None, 'SBQQ__StartDate__c': None, 'SBQQ__Status__c': 'Draft', 'SBQQ__SubscriptionTerm__c': None, 'SBQQ__Type__c': 'Quote', 'SubmittedDate__c': None, '_prior': {'ApprovalStatus__c': None, 'ReferralCode__c': None, 'SBQQ__BillingCity__c': 'San Diego', 'SBQQ__BillingFrequency__c': None, 'SBQQ__BillingName__c': 'Acme', 'SBQQ__BillingPostalCode__c': None, 'SBQQ__BillingStreet__c': None, 'SBQQ__EndDate__c': None, 'SBQQ__Introduction__c': None, 'SBQQ__Key__c': 'QATESTKEY01', 'SBQQ__MasterContract__c': None, 'SBQQ__MasterEvergreenContract__c': None, 'SBQQ__Notes__c': None, 'SBQQ__PaymentTerms__c': 'Net 30', 'SBQQ__Primary__c': True, 'SBQQ__RenewalTerm__c': None, 'SBQQ__RenewalUpliftRate__c': None, 'SBQQ__ShippingCountry__c': 'US', 'SBQQ__ShippingName__c': 'Acme', 'SBQQ__ShippingStreet__c': None, 'SBQQ__StartDate__c': None, 'SBQQ__Status__c': 'Draft', 'SBQQ__SubscriptionTerm__c': None, 'SBQQ__Type__c': 'Quote', 'SubmittedDate__c': None}, '_field_types': {'ApprovalStatus__c': 'picklist', 'ReferralCode__c': 'string', 'SBQQ__Account__c': 'reference', 'SBQQ__BillingCity__c': 'string', 'SBQQ__BillingFrequency__c': 'picklist', 'SBQQ__BillingName__c': 'string', 'SBQQ__BillingPostalCode__c': 'string', 'SBQQ__BillingStreet__c': 'textarea', 'SBQQ__EndDate__c': 'date', 'SBQQ__Introduction__c': 'textarea', 'SBQQ__Key__c': 'string', 'SBQQ__MasterContract__c': 'reference', 'SBQQ__MasterEvergreenContract__c': 'reference', 'SBQQ__Notes__c': 'textarea', 'SBQQ__PaymentTerms__c': 'picklist', 'SBQQ__Primary__c': 'boolean', 'SBQQ__RenewalTerm__c': 'double', 'SBQQ__RenewalUpliftRate__c': 'percent', 'SBQQ__ShippingCountry__c': 'string', 'SBQQ__ShippingName__c': 'string', 'SBQQ__ShippingStreet__c': 'textarea', 'SBQQ__StartDate__c': 'date', 'SBQQ__Status__c': 'picklist', 'SBQQ__SubscriptionTerm__c': 'double', 'SBQQ__Type__c': 'picklist', 'SubmittedDate__c': 'date', 'SubmittedUser__c': 'reference'}}
        result = evaluate(parse_formula('OR(\n    AND(\n        SBQQ__Primary__c == TRUE,\n        CASE(TEXT(SBQQ__Status__c), "In Review", 1, "Denied", 1, "Rejected", 1, 0) = 1\n    ),\n    IF(\n        NOT(ISBLANK(SBQQ__StartDate__c)) && NOT(ISBLANK(SBQQ__EndDate__c)) && SBQQ__EndDate__c >= SBQQ__StartDate__c,\n        AND(\n            SBQQ__SubscriptionTerm__c > 0,\n            MOD(SBQQ__SubscriptionTerm__c, 12) <> 0,\n            ISPICKVAL(SBQQ__BillingFrequency__c, "Annual")\n        ),\n        FALSE\n    ),\n    AND(\n        NOT(ISNULL(SBQQ__RenewalUpliftRate__c)),\n        -(COS(0) + SIN(PI() / 2)) - ATAN(1) * 4 + ASIN(1) * 2 < 2 ^ 2 ^ 1,\n        TAN(SBQQ__RenewalUpliftRate__c) > ACOS(0)\n    ),\n    OR(\n        UPPER(TRIM(SBQQ__BillingName__c)) <> UPPER(TRIM(SBQQ__ShippingName__c)),\n        LEN(LOWER(SBQQ__BillingStreet__c & " | " & SBQQ__ShippingStreet__c)) > 255,\n        LEFT(SBQQ__BillingPostalCode__c, 1) == "0" && RIGHT(SBQQ__BillingPostalCode__c, 1) == "0",\n        MID(NULLVALUE(SBQQ__ShippingCountry__c, "US"), 1, 2) <> "US",\n        REVERSE(LPAD(RPAD(SBQQ__BillingCity__c, 20, "."), 30, "*")) == "",\n        SUBSTITUTE(SBQQ__Notes__c, "TODO", "DONE") <> SBQQ__Notes__c,\n        FIND("urgent", LOWER(SBQQ__Notes__c & BR() & SBQQ__Introduction__c), 1) > 0,\n        BEGINS(SBQQ__Introduction__c, "DRAFT:"),\n        CONTAINS(SBQQ__Notes__c, "\\"verbatim\\"")\n    ),\n    OR(\n        REGEX(SBQQ__Key__c, "^[A-Z0-9]{8,}$") == FALSE,\n        ISPICKVAL(SBQQ__PaymentTerms__c, "Net 90"),\n        AND(NOT(ISBLANK(ReferralCode__c)), NOT(ISNUMBER(ReferralCode__c))),\n        VALUE(ReferralCode__c) > 999999\n    ),\n    OR(\n        AND(\n            NOT(ISNEW()),\n            ISCHANGED(SBQQ__Status__c),\n            TEXT(PRIORVALUE(SBQQ__Status__c)) == "Approved",\n            TEXT(SBQQ__Status__c) <> "Approved"\n        ),\n        AND(\n            NOT(ISNEW()),\n            ISCHANGED(SBQQ__Primary__c),\n            PRIORVALUE(SBQQ__Primary__c) == TRUE\n        )\n    ),\n    AND(\n        LEN(CASESAFEID(SBQQ__Account__c)) <> 18,\n        IF(\n            ISPICKVAL(SBQQ__Type__c, "Renewal"),\n            SBQQ__RenewalTerm__c <= 0 || ISNULL(SBQQ__MasterContract__c),\n            IF(\n                ISPICKVAL(SBQQ__Type__c, "Amendment"),\n                ISNULL(SBQQ__MasterContract__c) && ISNULL(SBQQ__MasterEvergreenContract__c),\n                FALSE\n            )\n        )\n    ),\n    AND(\n        TEXT(ApprovalStatus__c) == "Approved",\n        OR(\n            ISNULL(SubmittedDate__c),\n            ISNULL(SubmittedUser__c),\n            ISBLANK(TEXT(ApprovalStatus__c))\n        )\n    )\n)'), record, is_new=False)
        self.assertEqual(bool(result), False)


class GlobalRefTokenizationTests(unittest.TestCase):
    """$-references (e.g. $Setup.Bypass__c.Bypass_Validation__c) tokenize and
    parse into a dedicated GlobalRef AST node carrying the dotted path. This
    keeps them out of record-field walks (extract_fields) and lets the evaluator
    resolve them from record['_globals'] rather than the record dict itself."""

    def test_tokenizes_setup_three_part_path(self):
        from quopilot.rules.formula import tokenize
        toks = tokenize('$Setup.Bypass__c.Bypass_Validation__c')
        self.assertEqual([t.kind for t in toks], ['GLOBAL_REF', 'EOF'])
        self.assertEqual(toks[0].value, ('Setup', 'Bypass__c', 'Bypass_Validation__c'))

    def test_tokenizes_user_two_part_path(self):
        from quopilot.rules.formula import tokenize
        toks = tokenize('$User.ProfileId')
        self.assertEqual(toks[0].kind, 'GLOBAL_REF')
        self.assertEqual(toks[0].value, ('User', 'ProfileId'))

    def test_parses_into_global_ref_node(self):
        from quopilot.rules.formula import GlobalRef
        node = parse_formula('$Setup.Bypass__c.Bypass_Validation__c')
        self.assertIsInstance(node, GlobalRef)
        self.assertEqual(node.path, ('Setup', 'Bypass__c', 'Bypass_Validation__c'))

    def test_extract_global_refs_collects_paths(self):
        from quopilot.rules.formula import extract_global_refs
        node = parse_formula(
            'AND(NOT($Setup.Bypass__c.Bypass_Validation__c), '
            '$User.ProfileId == "abc")'
        )
        self.assertEqual(
            extract_global_refs(node),
            {('Setup', 'Bypass__c', 'Bypass_Validation__c'), ('User', 'ProfileId')},
        )

    def test_extract_fields_does_not_include_global_paths(self):
        # The bypass token wasn't a record field; record-field walks must not
        # pick it up or _attach_persisted_state would try to SOQL it.
        from quopilot.rules.formula import extract_fields
        node = parse_formula(
            'AND(NOT($Setup.Bypass__c.Bypass_Validation__c), SBQQ__Status__c = "Draft")'
        )
        self.assertEqual(extract_fields(node), {'SBQQ__Status__c'})


class GlobalRefEvaluationTests(unittest.TestCase):
    """Resolution from record['_globals'], a nested dict mirroring the dotted
    path. Missing → None (so 3VL can propagate). This is the resolution
    contract the (future) hydrator must produce."""

    def _eval(self, formula, globals_dict=None, record=None):
        rec = dict(record or {})
        if globals_dict is not None:
            rec['_globals'] = globals_dict
        return evaluate(parse_formula(formula), rec, is_new=False)

    def test_resolves_three_part_path(self):
        self.assertFalse(self._eval(
            '$Setup.Bypass__c.Bypass_Validation__c',
            {'Setup': {'Bypass__c': {'Bypass_Validation__c': False}}},
        ))
        self.assertTrue(self._eval(
            '$Setup.Bypass__c.Bypass_Validation__c',
            {'Setup': {'Bypass__c': {'Bypass_Validation__c': True}}},
        ))

    def test_missing_inner_segment_returns_none(self):
        self.assertIsNone(self._eval(
            '$Setup.Bypass__c.Bypass_Validation__c',
            {'Setup': {'Bypass__c': {}}},
        ))

    def test_missing_top_segment_returns_none(self):
        self.assertIsNone(self._eval(
            '$Setup.Bypass__c.Bypass_Validation__c',
            {'User': {'Id': 'x'}},
        ))

    def test_no_globals_key_at_all_returns_none(self):
        # Record came through with no _globals attached — still resolves to
        # None rather than KeyError'ing.
        self.assertIsNone(self._eval('$Setup.X.Y'))


class ThreeValuedLogicTests(unittest.TestCase):
    """Salesforce uses three-valued (Kleene) logic when an operand is null:
        NOT(null)         = null
        AND(null, true)   = null     AND(null, false) = false
        OR(null, true)    = true     OR(null, false)  = null
    Quopilot must match so bypass-wrapped rules behave correctly when the
    bypass record doesn't exist (no $Setup record → null → rule doesn't fire,
    matching SF). Probed via $-references because those are the simplest way
    to inject a null operand from a formula."""

    def _eval(self, formula, globals_dict=None):
        rec = {'_globals': globals_dict or {}}
        return evaluate(parse_formula(formula), rec, is_new=False)

    # NOT
    def test_NOT_null_is_null(self):
        self.assertIsNone(self._eval('NOT($Setup.X.Y)'))

    def test_NOT_true_is_false(self):
        self.assertFalse(self._eval('NOT($Setup.X.Y)',
                                    {'Setup': {'X': {'Y': True}}}))

    def test_NOT_false_is_true(self):
        self.assertTrue(self._eval('NOT($Setup.X.Y)',
                                   {'Setup': {'X': {'Y': False}}}))

    # AND function form
    def test_AND_null_true_is_null(self):
        self.assertIsNone(self._eval('AND($Setup.X.Y, TRUE)'))

    def test_AND_null_false_is_false(self):
        self.assertFalse(self._eval('AND($Setup.X.Y, FALSE)'))

    def test_AND_true_true_is_true(self):
        self.assertTrue(self._eval('AND($Setup.X.Y, TRUE)',
                                   {'Setup': {'X': {'Y': True}}}))

    # OR function form
    def test_OR_null_true_is_true(self):
        self.assertTrue(self._eval('OR($Setup.X.Y, TRUE)'))

    def test_OR_null_false_is_null(self):
        self.assertIsNone(self._eval('OR($Setup.X.Y, FALSE)'))

    def test_OR_false_false_is_false(self):
        self.assertFalse(self._eval('OR($Setup.X.Y, FALSE)',
                                    {'Setup': {'X': {'Y': False}}}))

    # && / || operators (same semantics as AND/OR)
    def test_double_amp_null_true_is_null(self):
        self.assertIsNone(self._eval('$Setup.X.Y && TRUE'))

    def test_double_amp_null_false_is_false(self):
        self.assertFalse(self._eval('$Setup.X.Y && FALSE'))

    def test_double_pipe_null_true_is_true(self):
        self.assertTrue(self._eval('$Setup.X.Y || TRUE'))

    def test_double_pipe_null_false_is_null(self):
        self.assertIsNone(self._eval('$Setup.X.Y || FALSE'))


class BypassWrappedRuleTests(unittest.TestCase):
    """End-to-end: the production bypass pattern
        AND(NOT($Setup.Bypass__c.Bypass_Validation__c), OR(<branches>))
    must match SF in all three states: bypass=false (fires normally),
    bypass=true (admin escape — never fires), missing record (never fires,
    via 3VL: NOT(null)=null → AND(null, true)=null → falsy)."""

    BYPASS_RULE = (
        'AND('
        ' NOT($Setup.Bypass__c.Bypass_Validation__c),'
        ' OR(SBQQ__Status__c == "Approved", SBQQ__Primary__c == TRUE)'
        ')'
    )

    def _fires(self, globals_dict, record):
        rec = dict(record)
        rec['_globals'] = globals_dict
        return bool(evaluate(parse_formula(self.BYPASS_RULE), rec, is_new=False))

    def test_bypass_false_and_branch_fires(self):
        # Org-default record exists, bypass=false: rule behaves normally.
        self.assertTrue(self._fires(
            {'Setup': {'Bypass__c': {'Bypass_Validation__c': False}}},
            {'SBQQ__Status__c': 'Approved', 'SBQQ__Primary__c': False},
        ))

    def test_bypass_false_and_branch_does_not_fire(self):
        self.assertFalse(self._fires(
            {'Setup': {'Bypass__c': {'Bypass_Validation__c': False}}},
            {'SBQQ__Status__c': 'Draft', 'SBQQ__Primary__c': False},
        ))

    def test_bypass_true_overrides_even_when_branch_would_fire(self):
        # Admin escape: bypass=true → NOT(true)=false → AND short-circuits.
        self.assertFalse(self._fires(
            {'Setup': {'Bypass__c': {'Bypass_Validation__c': True}}},
            {'SBQQ__Status__c': 'Approved', 'SBQQ__Primary__c': True},
        ))

    def test_missing_bypass_record_does_not_fire(self):
        # No record at any tier → NOT(null)=null → AND(null, true)=null →
        # falsy → rule does not fire. Matches SF when no custom-setting
        # records exist at user, profile, or org-default level.
        self.assertFalse(self._fires(
            {},
            {'SBQQ__Status__c': 'Approved', 'SBQQ__Primary__c': True},
        ))


class GlobalRefDescribeTests(unittest.TestCase):
    """The describer renders GlobalRef cleanly so plain-English explanations
    don't crash on bypass-wrapped rules."""

    def test_describe_renders_dollar_path(self):
        from quopilot.rules.formula import describe_formula
        out = describe_formula(parse_formula('$Setup.Bypass__c.Bypass_Validation__c'))
        self.assertIn('$Setup.Bypass__c.Bypass_Validation__c', out)
