import datetime
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import RestrictedError
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .formatting import format_money
from .forms import ExpenseDebtFormSet, ExpenseForm, IncomeDebtFormSet
from .models import (
    Category,
    Debt,
    Expense,
    ExpenseTag,
    Income,
    Investment,
    Person,
    Repayment,
    YearGoal,
)


def debt_formset_data(*rows, initial_forms=0):
    """POST data for the debts formset of the expense form, one dict per row."""
    data = {
        "debts-TOTAL_FORMS": str(len(rows)),
        "debts-INITIAL_FORMS": str(initial_forms),
    }
    for index, row in enumerate(rows):
        for field, value in row.items():
            data[f"debts-{index}-{field}"] = value
    return data


class MoneyFormattingTests(TestCase):
    def test_format_money_always_shows_two_decimal_places(self):
        self.assertEqual(format_money(Decimal("19.5")), "19.50")
        self.assertEqual(format_money(Decimal("51.5000000000000")), "51.50")


class TransactionCategoryValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="validator", password="pw")

    def test_transactions_accept_matching_category_type(self):
        for model, category_type in [
            (Expense, Category.Type.EXPENSE),
            (Income, Category.Type.INCOME),
            (Investment, Category.Type.INVESTMENT),
        ]:
            with self.subTest(model=model.__name__):
                category = Category.objects.create(name="Match", type=category_type)
                model(
                    user=self.user, category=category, amount=Decimal("1.00")
                ).full_clean()

    def test_transactions_reject_mismatched_category_type(self):
        for model, category_type in [
            (Expense, Category.Type.INCOME),
            (Income, Category.Type.INVESTMENT),
            (Investment, Category.Type.EXPENSE),
        ]:
            with self.subTest(model=model.__name__):
                category = Category.objects.create(name="Mismatch", type=category_type)
                with self.assertRaises(ValidationError) as ctx:
                    model(
                        user=self.user, category=category, amount=Decimal("1.00")
                    ).full_clean()
                self.assertIn("category", ctx.exception.message_dict)

    def test_clean_without_category_does_not_crash(self):
        for model in (Expense, Income, Investment):
            with self.subTest(model=model.__name__):
                model(user=self.user, amount=Decimal("1.00")).clean()


class DebtModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw")
        self.expense = Expense.objects.create(
            user=self.user,
            amount=Decimal("60.00"),
            category=Category.objects.create(name="Food"),
        )
        self.income = Income.objects.create(
            user=self.user,
            amount=Decimal("500.00"),
            category=Category.objects.create(name="Loans", type=Category.Type.INCOME),
        )
        self.person = Person.objects.create(user=self.user, name="Bob")

    def test_debt_rejects_a_person_of_another_user(self):
        other_user = User.objects.create_user(username="carol", password="pw")
        stranger = Person.objects.create(user=other_user, name="Bob")

        for field, transaction in (("expense", self.expense), ("income", self.income)):
            with self.subTest(transaction=field):
                with self.assertRaises(ValidationError) as ctx:
                    Debt(
                        **{field: transaction},
                        person=stranger,
                        direction=Debt.Direction.OWED_BY_ME,
                        amount=Decimal("10.00"),
                    ).full_clean()

                self.assertIn("person", ctx.exception.message_dict)

    def test_debt_belongs_to_either_an_expense_or_an_income(self):
        for transactions in ({}, {"expense": self.expense, "income": self.income}):
            with self.subTest(transactions=list(transactions)):
                with self.assertRaises(ValidationError):
                    Debt(
                        **transactions,
                        person=self.person,
                        direction=Debt.Direction.OWED_BY_ME,
                        amount=Decimal("10.00"),
                    ).full_clean()

    def test_income_debt_must_be_owed_by_the_user(self):
        Debt(
            income=self.income,
            person=self.person,
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("10.00"),
        ).full_clean()

        with self.assertRaises(ValidationError):
            Debt(
                income=self.income,
                person=self.person,
                direction=Debt.Direction.OWED_TO_ME,
                amount=Decimal("10.00"),
            ).full_clean()

    def test_debt_amount_must_be_positive(self):
        with self.assertRaises(ValidationError) as ctx:
            Debt(
                expense=self.expense, person=self.person, amount=Decimal("0.00")
            ).full_clean()

        self.assertIn("amount", ctx.exception.message_dict)

    def test_debt_is_settled_on_its_latest_repayment_once_they_add_up(self):
        debt = Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("50.00")
        )

        debt.repayments.create(amount=Decimal("20.00"), date=datetime.date(2026, 3, 1))
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

        # Recorded last, but paid before the other one.
        earlier = debt.repayments.create(
            amount=Decimal("30.00"), date=datetime.date(2026, 2, 1)
        )
        debt.refresh_from_db()
        self.assertEqual(debt.settled_on, datetime.date(2026, 3, 1))

        earlier.delete()
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

    def test_pay_off_repays_only_what_is_left(self):
        debt = Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("50.00")
        )
        debt.repayments.create(amount=Decimal("20.00"), date=datetime.date(2026, 2, 1))

        debt.pay_off()
        debt.pay_off()

        self.assertEqual(
            list(debt.repayments.values_list("date", "amount")),
            [
                (timezone.localdate(), Decimal("30.00")),
                (datetime.date(2026, 2, 1), Decimal("20.00")),
            ],
        )
        debt.refresh_from_db()
        self.assertEqual(debt.settled_on, timezone.localdate())

    def test_reopen_undoes_only_the_latest_repayment_of_a_settled_debt(self):
        debt = Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("50.00")
        )
        debt.repayments.create(amount=Decimal("20.00"), date=datetime.date(2026, 2, 1))

        self.assertIsNone(debt.reopen())
        self.assertEqual(debt.repayments.count(), 1)

        debt.pay_off(datetime.date(2026, 3, 1))
        undone = debt.reopen()

        self.assertEqual(
            (undone.date, undone.amount), (datetime.date(2026, 3, 1), Decimal("30.00"))
        )
        self.assertEqual(
            list(debt.repayments.values_list("amount", flat=True)), [Decimal("20.00")]
        )
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

    def test_repayment_cannot_be_more_than_what_is_left(self):
        debt = Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("50.00")
        )
        debt.repayments.create(amount=Decimal("20.00"))

        Repayment(debt=debt, amount=Decimal("30.00")).full_clean()
        with self.assertRaises(ValidationError) as ctx:
            Repayment(debt=debt, amount=Decimal("30.01")).full_clean()

        self.assertEqual(
            ctx.exception.message_dict["amount"], ["Only 30.00 is left to pay."]
        )

    def test_repayment_amount_must_be_positive(self):
        debt = Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("50.00")
        )

        with self.assertRaises(ValidationError) as ctx:
            Repayment(debt=debt, amount=Decimal("0.00")).full_clean()

        self.assertIn("amount", ctx.exception.message_dict)

    def test_with_repaid_annotates_what_was_paid_back_and_what_is_left(self):
        Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("10.00")
        )
        partly_repaid = Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("50.00")
        )
        partly_repaid.repayments.create(
            amount=Decimal("15.00"), date=datetime.date(2026, 2, 1)
        )
        partly_repaid.repayments.create(
            amount=Decimal("5.00"), date=datetime.date(2026, 3, 1)
        )

        self.assertEqual(
            [(debt.repaid, debt.remaining) for debt in Debt.objects.with_repaid()],
            [
                (Decimal("0.00"), Decimal("10.00")),
                (Decimal("20.00"), Decimal("30.00")),
            ],
        )

    def test_person_with_debts_cannot_be_deleted(self):
        Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("10.00")
        )

        with self.assertRaises(RestrictedError):
            self.person.delete()

    def test_deleting_a_user_deletes_their_people_and_debts(self):
        Debt.objects.create(
            expense=self.expense, person=self.person, amount=Decimal("10.00")
        ).pay_off()
        Debt.objects.create(
            income=self.income,
            person=self.person,
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("200.00"),
        )

        self.user.delete()

        self.assertFalse(Person.objects.exists())
        self.assertFalse(Debt.objects.exists())
        self.assertFalse(Repayment.objects.exists())


class YearGoalModelTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username="alice", password="secret123")
        self.goal = YearGoal(user=user, year=2025, amount=Decimal("3650.00"))

    def test_planned_spending_counts_the_given_day_as_gone_through(self):
        self.assertEqual(
            self.goal.planned_spending(datetime.date(2025, 1, 1)), Decimal("10.00")
        )
        self.assertEqual(
            self.goal.planned_spending(datetime.date(2025, 2, 10)), Decimal("410.00")
        )

    def test_planned_spending_is_the_whole_goal_on_the_last_day(self):
        for day in (datetime.date(2025, 12, 31), datetime.date(2024, 12, 31)):
            with self.subTest(day=day):
                self.assertEqual(self.goal.planned_spending(day), Decimal("3650.00"))

    def test_planned_spending_spreads_the_goal_over_366_days_in_a_leap_year(self):
        self.goal.amount = Decimal("3660.00")

        self.assertEqual(
            self.goal.planned_spending(datetime.date(2024, 3, 1)), Decimal("610.00")
        )


class RepaySettledDebtsMigrationTests(TransactionTestCase):
    def test_each_settled_debt_gets_one_repayment_of_its_amount(self):
        before = [("money_app", "0005_repayment")]
        executor = MigrationExecutor(connection)
        executor.migrate(before)
        apps = executor.loader.project_state(before).apps
        user = apps.get_model("auth", "User").objects.create(username="alice")
        expense = apps.get_model("money_app", "Expense").objects.create(
            user=user,
            amount=Decimal("60.00"),
            category=apps.get_model("money_app", "Category").objects.create(
                name="Food"
            ),
        )
        Person = apps.get_model("money_app", "Person")
        settled = apps.get_model("money_app", "Debt").objects.create(
            expense=expense,
            person=Person.objects.create(user=user, name="Bob", normalized_name="bob"),
            amount=Decimal("20.00"),
            settled_on=datetime.date(2026, 5, 2),
        )
        apps.get_model("money_app", "Debt").objects.create(
            expense=expense,
            person=Person.objects.create(
                user=user, name="Carol", normalized_name="carol"
            ),
            amount=Decimal("15.00"),
        )

        executor = MigrationExecutor(connection)
        executor.migrate([("money_app", "0006_repay_settled_debts")])

        self.assertEqual(
            list(Repayment.objects.values_list("debt", "date", "amount")),
            [(settled.id, datetime.date(2026, 5, 2), Decimal("20.00"))],
        )


class ExpenseShareTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw")
        self.food = Category.objects.create(name="Food")
        self.bob = Person.objects.create(user=self.user, name="Bob")

    def test_share_of_an_unshared_expense_is_its_amount(self):
        Expense.objects.create(
            user=self.user, amount=Decimal("12.30"), category=self.food
        )

        self.assertEqual(Expense.objects.with_share().get().share, Decimal("12.30"))

    def test_share_subtracts_what_others_owe_whether_paid_back_or_not(self):
        expense = Expense.objects.create(
            user=self.user, amount=Decimal("90.00"), category=self.food
        )
        Debt.objects.create(
            expense=expense, person=self.bob, amount=Decimal("30.00")
        ).repayments.create(amount=Decimal("10.00"))
        Debt.objects.create(
            expense=expense,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("20.00"),
        ).pay_off()

        self.assertEqual(Expense.objects.with_share().get().share, Decimal("40.00"))

    def test_share_keeps_what_the_user_owes_others(self):
        expense = Expense.objects.create(
            user=self.user, amount=Decimal("14.50"), category=self.food
        )
        Debt.objects.create(
            expense=expense,
            person=self.bob,
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("14.50"),
        )

        self.assertEqual(Expense.objects.with_share().get().share, Decimal("14.50"))


class IncomeShareTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw")
        self.loans = Category.objects.create(name="Loans", type=Category.Type.INCOME)
        self.bob = Person.objects.create(user=self.user, name="Bob")

    def test_share_of_an_income_without_debts_is_its_amount(self):
        Income.objects.create(
            user=self.user, amount=Decimal("1500.00"), category=self.loans
        )

        self.assertEqual(Income.objects.with_share().get().share, Decimal("1500.00"))

    def test_share_subtracts_what_the_user_owes_whether_paid_back_or_not(self):
        income = Income.objects.create(
            user=self.user, amount=Decimal("1000.00"), category=self.loans
        )
        Debt.objects.create(
            income=income,
            person=self.bob,
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("500.00"),
        ).repayments.create(amount=Decimal("200.00"))
        Debt.objects.create(
            income=income,
            person=Person.objects.create(user=self.user, name="Carol"),
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("100.00"),
        ).pay_off()

        self.assertEqual(Income.objects.with_share().get().share, Decimal("400.00"))


class ExpenseFormTests(TestCase):
    def test_form_accepts_single_category(self):
        food = Category.objects.create(name="Food")

        form = ExpenseForm(
            data={
                "description": "Lunch",
                "date": "2026-04-22",
                "amount": "19.50",
                "category": food.pk,
            }
        )

        self.assertTrue(form.is_valid(), form.errors)

        expense = form.save(commit=False)

        self.assertEqual(expense.category, food)

    def test_form_allows_blank_description(self):
        food = Category.objects.create(name="Food")

        form = ExpenseForm(
            data={
                "description": "",
                "date": "2026-04-22",
                "amount": "19.50",
                "category": food.pk,
            }
        )

        self.assertTrue(form.is_valid(), form.errors)

    def test_form_requires_amount(self):
        food = Category.objects.create(name="Food")

        form = ExpenseForm(
            data={
                "description": "Lunch",
                "date": "2026-04-22",
                "amount": "",
                "category": food.pk,
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("amount", form.errors)

    def test_form_defaults_blank_date_to_current_date(self):
        food = Category.objects.create(name="Food")
        before = timezone.localdate()

        form = ExpenseForm(
            data={
                "description": "Lunch",
                "date": "",
                "amount": "19.50",
                "category": food.pk,
            }
        )

        self.assertTrue(form.is_valid(), form.errors)

        expense = form.save(commit=False)
        expense.user = User.objects.create_user(username="alice", password="secret123")
        expense.save()
        after = timezone.localdate()

        self.assertGreaterEqual(expense.date, before)
        self.assertLessEqual(expense.date, after)

    def test_form_requires_category(self):
        form = ExpenseForm(
            data={
                "description": "Lunch",
                "date": "2026-04-22",
                "amount": "19.50",
                "category": "",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("category", form.errors)

    def test_form_creates_new_tags_once_even_when_casing_differs(self):
        food = Category.objects.create(name="Food")
        user = User.objects.create_user(username="alice", password="secret123")

        form = ExpenseForm(
            data={
                "description": "Lunch",
                "date": "2026-04-22",
                "amount": "19.50",
                "category": food.pk,
                "tags": json.dumps(["Groceries", " groceries ", "Take Away"]),
            },
            user=user,
        )

        self.assertTrue(form.is_valid(), form.errors)

        expense = form.save()

        self.assertEqual(expense.user, user)
        self.assertCountEqual(
            expense.tags.values_list("name", flat=True),
            ["Groceries", "Take Away"],
        )
        self.assertEqual(ExpenseTag.objects.filter(user=user).count(), 2)

    def test_form_reuses_existing_tags_for_the_same_user_case_insensitively(self):
        food = Category.objects.create(name="Food")
        user = User.objects.create_user(username="alice", password="secret123")
        existing_tag = ExpenseTag.objects.create(user=user, name="Coffee")

        form = ExpenseForm(
            data={
                "description": "Morning coffee",
                "date": "2026-04-22",
                "amount": "4.25",
                "category": food.pk,
                "tags": json.dumps(["coffee"]),
            },
            user=user,
        )

        self.assertTrue(form.is_valid(), form.errors)

        expense = form.save()

        self.assertCountEqual(
            expense.tags.values_list("id", flat=True), [existing_tag.id]
        )
        self.assertEqual(ExpenseTag.objects.filter(user=user).count(), 1)

    def test_form_creates_user_specific_tags(self):
        food = Category.objects.create(name="Food")
        user = User.objects.create_user(username="alice", password="secret123")
        other_user = User.objects.create_user(username="bob", password="secret123")
        ExpenseTag.objects.create(user=other_user, name="Coffee")

        form = ExpenseForm(
            data={
                "description": "Coffee run",
                "date": "2026-04-22",
                "amount": "5.00",
                "category": food.pk,
                "tags": json.dumps(["coffee"]),
            },
            user=user,
        )

        self.assertTrue(form.is_valid(), form.errors)

        expense = form.save()

        tag = expense.tags.get()
        self.assertEqual(tag.user, user)
        self.assertEqual(ExpenseTag.objects.filter(normalized_name="coffee").count(), 2)


class ExpenseDebtFormSetTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw")
        self.expense = Expense.objects.create(
            user=self.user,
            amount=Decimal("60.00"),
            category=Category.objects.create(name="Food"),
        )

    def formset(self, *rows, initial_forms=0):
        return ExpenseDebtFormSet(
            debt_formset_data(*rows, initial_forms=initial_forms),
            instance=self.expense,
            user=self.user,
        )

    def test_formset_saves_debts_and_reuses_people_ignoring_case(self):
        Person.objects.create(user=self.user, name="Bob")
        formset = self.formset(
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "bob",
                "amount": "20.00",
            },
            {
                "direction": Debt.Direction.OWED_BY_ME,
                "person_name": "  Carol   Smith ",
                "amount": "5.00",
            },
        )

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(
            list(self.expense.debts.values_list("person__name", "direction", "amount")),
            [
                ("Bob", Debt.Direction.OWED_TO_ME, Decimal("20.00")),
                ("Carol Smith", Debt.Direction.OWED_BY_ME, Decimal("5.00")),
            ],
        )
        self.assertEqual(Person.objects.filter(user=self.user).count(), 2)

    def test_formset_does_not_reuse_another_users_person(self):
        other_user = User.objects.create_user(username="carol", password="pw")
        stranger = Person.objects.create(user=other_user, name="Bob")
        formset = self.formset(
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "Bob",
                "amount": "20.00",
            },
        )

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        person = self.expense.debts.get().person
        self.assertEqual(person.user, self.user)
        self.assertNotEqual(person, stranger)

    def test_formset_rejects_debts_owed_to_user_above_the_expense_amount(self):
        formset = self.formset(
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "Bob",
                "amount": "40.00",
            },
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "Carol",
                "amount": "30.00",
            },
        )

        self.assertFalse(formset.is_valid())
        self.assertIn(
            "People can't owe you more than the expense amount.",
            formset.non_form_errors(),
        )

    def test_formset_rejects_debts_user_owes_above_the_expense_amount(self):
        formset = self.formset(
            {
                "direction": Debt.Direction.OWED_BY_ME,
                "person_name": "Bob",
                "amount": "60.01",
            },
        )

        self.assertFalse(formset.is_valid())
        self.assertIn(
            "You can't owe more than the expense amount.", formset.non_form_errors()
        )

    def test_formset_ignores_removed_and_blank_rows(self):
        formset = self.formset(
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "Bob",
                "amount": "50.00",
                "DELETE": "on",
            },
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "",
                "amount": "",
            },
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "Carol",
                "amount": "30.00",
            },
        )

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(
            list(self.expense.debts.values_list("person__name", flat=True)), ["Carol"]
        )

    def test_paid_checkbox_settles_and_reopens_a_debt(self):
        debt = Debt.objects.create(
            expense=self.expense,
            person=Person.objects.create(user=self.user, name="Bob"),
            amount=Decimal("20.00"),
        )
        row = {
            "id": str(debt.pk),
            "direction": Debt.Direction.OWED_TO_ME,
            "person_name": "Bob",
            "amount": "20.00",
        }

        formset = self.formset({**row, "paid": "on"}, initial_forms=1)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        debt.refresh_from_db()
        self.assertEqual(debt.settled_on, timezone.localdate())
        self.assertEqual(
            list(debt.repayments.values_list("amount", flat=True)), [Decimal("20.00")]
        )

        formset = self.formset(row, initial_forms=1)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)
        self.assertFalse(debt.repayments.exists())

    def test_paid_checkbox_repays_what_is_left_and_unticking_undoes_only_that(self):
        debt = Debt.objects.create(
            expense=self.expense,
            person=Person.objects.create(user=self.user, name="Bob"),
            amount=Decimal("50.00"),
        )
        debt.repayments.create(amount=Decimal("20.00"), date=datetime.date(2026, 2, 1))
        row = {
            "id": str(debt.pk),
            "direction": Debt.Direction.OWED_TO_ME,
            "person_name": "Bob",
            "amount": "50.00",
        }

        formset = self.formset({**row, "paid": "on"}, initial_forms=1)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(
            list(debt.repayments.values_list("date", "amount")),
            [
                (timezone.localdate(), Decimal("30.00")),
                (datetime.date(2026, 2, 1), Decimal("20.00")),
            ],
        )

        formset = self.formset(row, initial_forms=1)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(
            list(debt.repayments.values_list("date", "amount")),
            [(datetime.date(2026, 2, 1), Decimal("20.00"))],
        )
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

    def test_changing_the_amount_of_a_paid_debt_changes_its_latest_repayment(self):
        debt = Debt.objects.create(
            expense=self.expense,
            person=Person.objects.create(user=self.user, name="Bob"),
            amount=Decimal("35.00"),
        )
        debt.repayments.create(amount=Decimal("10.00"), date=datetime.date(2026, 2, 1))
        debt.pay_off(datetime.date(2026, 3, 1))
        row = {
            "id": str(debt.pk),
            "direction": Debt.Direction.OWED_TO_ME,
            "person_name": "Bob",
            "paid": "on",
        }
        february = (datetime.date(2026, 2, 1), Decimal("10.00"))

        for amount, repayments in (
            ("30.00", [(datetime.date(2026, 3, 1), Decimal("20.00")), february]),
            ("40.00", [(datetime.date(2026, 3, 1), Decimal("30.00")), february]),
            # Covered by the earlier repayment alone, which then settles it.
            ("10.00", [february]),
        ):
            with self.subTest(amount=amount):
                formset = self.formset({**row, "amount": amount}, initial_forms=1)
                self.assertTrue(formset.is_valid(), formset.errors)
                formset.save()

                self.assertEqual(
                    list(debt.repayments.values_list("date", "amount")), repayments
                )
                debt.refresh_from_db()
                self.assertEqual(debt.settled_on, repayments[0][0])

    def test_formset_rejects_an_amount_below_what_was_paid_back(self):
        debt = Debt.objects.create(
            expense=self.expense,
            person=Person.objects.create(user=self.user, name="Bob"),
            amount=Decimal("50.00"),
        )
        debt.repayments.create(amount=Decimal("20.00"), date=datetime.date(2026, 2, 1))
        row = {
            "id": str(debt.pk),
            "direction": Debt.Direction.OWED_TO_ME,
            "person_name": "Bob",
        }

        formset = self.formset({**row, "amount": "19.99"}, initial_forms=1)
        self.assertFalse(formset.is_valid())
        self.assertEqual(
            formset.errors[0]["amount"],
            ["Can't be less than the 20.00 already paid back."],
        )

        # Lowered to what was paid back, the debt is settled.
        formset = self.formset({**row, "amount": "20.00"}, initial_forms=1)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        debt.refresh_from_db()
        self.assertEqual(debt.settled_on, datetime.date(2026, 2, 1))


class IncomeDebtFormSetTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="pw")
        self.income = Income.objects.create(
            user=self.user,
            amount=Decimal("500.00"),
            category=Category.objects.create(name="Loans", type=Category.Type.INCOME),
        )

    def formset(self, *rows, initial_forms=0):
        return IncomeDebtFormSet(
            debt_formset_data(*rows, initial_forms=initial_forms),
            instance=self.income,
            user=self.user,
        )

    def test_formset_saves_debts_the_user_owes_up_to_the_whole_income(self):
        formset = self.formset(
            {"person_name": "Bob", "amount": "450.00"},
            # The form has no direction field, so a submitted one is ignored.
            {
                "direction": Debt.Direction.OWED_TO_ME,
                "person_name": "Carol",
                "amount": "50.00",
            },
        )

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(
            list(
                self.income.debts.values_list(
                    "person__name", "person__user", "direction", "amount"
                )
            ),
            [
                ("Bob", self.user.id, Debt.Direction.OWED_BY_ME, Decimal("450.00")),
                ("Carol", self.user.id, Debt.Direction.OWED_BY_ME, Decimal("50.00")),
            ],
        )

    def test_formset_rejects_debts_above_the_income_amount(self):
        formset = self.formset(
            {"person_name": "Bob", "amount": "300.00"},
            {"person_name": "Carol", "amount": "200.01"},
        )

        self.assertFalse(formset.is_valid())
        self.assertIn(
            "You can't owe more than the income amount.", formset.non_form_errors()
        )


class AuthenticatedExpenseViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="secret123")
        self.other_user = User.objects.create_user(username="bob", password="secret123")
        self.food = Category.objects.create(name="Food")
        self.travel = Category.objects.create(name="Travel")

    def test_expenses_requires_login(self):
        response = self.client.get(reverse("money_app:expenses"))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('money_app:expenses')}",
        )

    def test_logged_in_user_sees_only_their_expenses(self):
        own_expense = Expense.objects.create(
            user=self.user,
            description="Lunch",
            amount="19.50",
            category=self.food,
        )
        Expense.objects.create(
            user=self.other_user,
            description="Dinner",
            amount="32.00",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:expenses"))

        self.assertContains(response, own_expense.description)
        self.assertNotContains(response, "Dinner")

    def test_expenses_shows_add_expense_link(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:expenses"))

        self.assertContains(response, "Expense Tracker")
        self.assertContains(response, reverse("money_app:expenses"))
        self.assertContains(response, reverse("money_app:add_expense"))
        self.assertContains(response, "Add new expense")
        self.assertContains(response, "No expenses yet.")

    def test_expenses_shows_expenses_in_table(self):
        Expense.objects.create(
            user=self.user,
            description="Lunch",
            amount="19.50",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:expenses"))

        self.assertContains(response, "Description")
        self.assertContains(response, "Date")
        self.assertContains(response, "Amount")
        self.assertContains(response, "Category")
        self.assertContains(response, "Tags")
        self.assertContains(response, "Lunch")
        self.assertContains(response, "Filter date")
        self.assertContains(response, "Sort amount")
        self.assertContains(response, "Filter category")
        self.assertContains(response, "Filter tags")

    def test_expenses_formats_expense_amounts_to_two_decimal_places(self):
        Expense.objects.create(
            user=self.user,
            description="Lunch",
            amount=Decimal("19.5"),
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:expenses"))

        self.assertContains(response, '<td class="cell-amount">19.50</td>', html=True)

    def test_expenses_displays_date_without_time(self):
        Expense.objects.create(
            user=self.user,
            description="Coffee",
            date=datetime.date(2026, 4, 22),
            amount="3.50",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:expenses"))

        self.assertContains(response, "April 22, 2026")
        self.assertNotContains(response, "midnight")

    def test_expenses_filters_by_specific_day(self):
        Expense.objects.create(
            user=self.user,
            description="Lunch",
            date=datetime.date(2026, 4, 22),
            amount="12.00",
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Taxi",
            date=datetime.date(2026, 4, 23),
            amount="25.00",
            category=self.travel,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:expenses"), {"date": "2026-04-22"}
        )

        self.assertContains(response, "Lunch")
        self.assertNotContains(response, "Taxi")

    def test_expenses_filters_by_month_year_amount_range_and_category(self):
        Expense.objects.create(
            user=self.user,
            description="Train",
            date=datetime.date(2026, 4, 15),
            amount="45.00",
            category=self.travel,
        )
        Expense.objects.create(
            user=self.user,
            description="Breakfast",
            date=datetime.date(2026, 4, 16),
            amount="8.00",
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Flight",
            date=datetime.date(2025, 4, 16),
            amount="200.00",
            category=self.travel,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:expenses"),
            {
                "month_year": "2026-04",
                "amount_min": "20",
                "amount_max": "100",
                "category": str(self.travel.id),
            },
        )

        self.assertContains(response, "Train")
        self.assertNotContains(response, "Breakfast")
        self.assertNotContains(response, "Flight")

    def test_expenses_filters_by_multiple_tags(self):
        coffee = ExpenseTag.objects.create(user=self.user, name="Coffee")
        weekday = ExpenseTag.objects.create(user=self.user, name="Weekday")
        weekend = ExpenseTag.objects.create(user=self.user, name="Weekend")

        coffee_expense = Expense.objects.create(
            user=self.user,
            description="Cafe stop",
            date=datetime.date(2026, 4, 15),
            amount="4.50",
            category=self.food,
        )
        coffee_expense.tags.add(coffee)

        commute_expense = Expense.objects.create(
            user=self.user,
            description="Morning train",
            date=datetime.date(2026, 4, 15),
            amount="12.00",
            category=self.travel,
        )
        commute_expense.tags.add(weekday)

        brunch_expense = Expense.objects.create(
            user=self.user,
            description="Sunday brunch",
            date=datetime.date(2026, 4, 16),
            amount="18.00",
            category=self.food,
        )
        brunch_expense.tags.add(weekend)

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:expenses"),
            [("tag", str(coffee.id)), ("tag", str(weekend.id))],
        )

        self.assertContains(response, "Cafe stop")
        self.assertContains(response, "Sunday brunch")
        self.assertNotContains(response, "Morning train")

    def test_expenses_month_filter_does_not_match_same_month_other_years(self):
        Expense.objects.create(
            user=self.user,
            description="Hotel 2026",
            date=datetime.date(2026, 5, 10),
            amount="120.00",
            category=self.travel,
        )
        Expense.objects.create(
            user=self.user,
            description="Hotel 2025",
            date=datetime.date(2025, 5, 10),
            amount="110.00",
            category=self.travel,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:expenses"), {"month_year": "2026-05"}
        )

        self.assertContains(response, "Hotel 2026")
        self.assertNotContains(response, "Hotel 2025")

    def test_expenses_filters_by_min_amount_only(self):
        Expense.objects.create(
            user=self.user,
            description="Cheap snack",
            date=datetime.date(2026, 4, 20),
            amount="4.00",
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Big dinner",
            date=datetime.date(2026, 4, 20),
            amount="40.00",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:expenses"), {"amount_min": "10"})

        self.assertContains(response, "Big dinner")
        self.assertNotContains(response, "Cheap snack")

    def test_expenses_ignores_malformed_filters(self):
        Expense.objects.create(
            user=self.user,
            description="Lunch",
            amount="19.50",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        for params in (
            {"date": "2026-02-30"},
            {"date": "garbage"},
            {"year": "0"},
            {"year": "10000"},
            {"month_year": "0000-01"},
            {"amount_min": "Infinity"},
            {"amount_max": "NaN"},
            {"category": "99999999999999999999"},
        ):
            with self.subTest(params=params):
                response = self.client.get(reverse("money_app:expenses"), params)

                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["has_active_filters"])
                self.assertContains(response, "Lunch")

    def test_expenses_sorts_by_amount_ascending(self):
        Expense.objects.create(
            user=self.user,
            description="Expensive",
            date=datetime.date(2026, 4, 20),
            amount="40.00",
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Cheap",
            date=datetime.date(2026, 4, 20),
            amount="5.00",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:expenses"), {"sort": "amount_asc"}
        )
        content = response.content.decode()

        self.assertLess(content.index("Cheap"), content.index("Expensive"))

    def test_add_expense_requires_login(self):
        response = self.client.get(reverse("money_app:add_expense"))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('money_app:add_expense')}",
        )

    def test_logged_in_user_can_delete_their_own_expense(self):
        expense = Expense.objects.create(
            user=self.user,
            description="Delete me",
            date=datetime.date(2026, 4, 22),
            amount="10.00",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.post(
            reverse("money_app:delete_expense", args=[expense.id])
        )

        self.assertRedirects(response, reverse("money_app:expenses"))
        self.assertFalse(Expense.objects.filter(id=expense.id).exists())

    def test_user_cannot_delete_another_users_expense(self):
        expense = Expense.objects.create(
            user=self.other_user,
            description="Do not delete",
            date=datetime.date(2026, 4, 22),
            amount="10.00",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.post(
            reverse("money_app:delete_expense", args=[expense.id])
        )

        self.assertEqual(response.status_code, 404)
        self.assertTrue(Expense.objects.filter(id=expense.id).exists())

    def test_dashboard_shows_monthly_goal_progress_from_year_goal(self):
        today = timezone.localdate()
        YearGoal.objects.create(
            user=self.user,
            year=today.year,
            amount=Decimal("1200.00"),
        )
        Expense.objects.create(
            user=self.user,
            description="This month",
            date=today,
            amount=Decimal("25.00"),
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:dashboard"))

        self.assertEqual(response.context["month_total"], Decimal("25.00"))
        self.assertEqual(response.context["monthly_goal"], Decimal("100.00"))
        self.assertEqual(response.context["monthly_goal_percent"], "25")
        self.assertEqual(response.context["monthly_goal_progress_width"], "25")
        self.assertEqual(response.context["ytd_total"], Decimal("25.00"))
        self.assertEqual(response.context["ytd_goal_percent"], "2.08")
        self.assertEqual(response.context["ytd_goal_progress_width"], "2.08")
        self.assertContains(response, "Monthly goal")
        self.assertContains(response, "100.00")
        self.assertContains(response, "25% used")
        self.assertContains(response, "Year goal")
        self.assertContains(response, "1200.00")
        self.assertContains(response, "2.08% used")
        self.assertContains(response, reverse("money_app:add_expense"))
        self.assertContains(response, reverse("money_app:add_year_goal"))

    def test_dashboard_shows_money_ahead_of_plan(self):
        YearGoal.objects.create(user=self.user, year=2025, amount=Decimal("3650.00"))
        YearGoal.objects.create(
            user=self.other_user, year=2025, amount=Decimal("9999.00")
        )
        for user, day, amount in (
            (self.user, datetime.date(2025, 1, 5), "100.00"),
            # Later this year, but it still counts towards the year to date.
            (self.user, datetime.date(2025, 6, 1), "50.00"),
            (self.user, datetime.date(2024, 12, 31), "1000.00"),
            (self.other_user, datetime.date(2025, 1, 5), "1000.00"),
        ):
            Expense.objects.create(
                user=user,
                description="Groceries",
                date=day,
                amount=Decimal(amount),
                category=self.food,
            )

        self.client.login(username="alice", password="secret123")
        with mock.patch(
            "money_app.views.views.timezone.localdate",
            return_value=datetime.date(2025, 1, 31),
        ):
            response = self.client.get(reverse("money_app:dashboard"))

        self.assertEqual(response.context["plan_to_date"], Decimal("310.00"))
        self.assertEqual(response.context["plan_difference"], Decimal("160.00"))
        self.assertFalse(response.context["plan_is_behind"])
        self.assertContains(response, "Ahead of plan")
        self.assertContains(response, "Plan to date: 310.00")

    def test_dashboard_shows_money_behind_plan_from_users_share(self):
        YearGoal.objects.create(user=self.user, year=2025, amount=Decimal("3650.00"))
        trip = Expense.objects.create(
            user=self.user,
            description="Trip",
            date=datetime.date(2025, 1, 2),
            amount=Decimal("100.00"),
            category=self.food,
        )
        Debt.objects.create(
            expense=trip,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("40.00"),
        )

        self.client.login(username="alice", password="secret123")
        with mock.patch(
            "money_app.views.views.timezone.localdate",
            return_value=datetime.date(2025, 1, 2),
        ):
            response = self.client.get(reverse("money_app:dashboard"))

        # The plan is 20.00 by Jan 2; the user's share of the trip is 60.00.
        self.assertEqual(response.context["plan_difference"], Decimal("40.00"))
        self.assertTrue(response.context["plan_is_behind"])
        self.assertContains(response, "Behind plan")

    def test_dashboard_plan_card_says_when_no_year_goal_is_set(self):
        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:dashboard"))

        self.assertIsNone(response.context["plan_difference"])
        self.assertFalse(response.context["plan_is_behind"])
        self.assertContains(response, "Ahead of plan")
        self.assertContains(response, "No year goal set")

    def test_dashboard_category_table_sums_whole_month_for_current_user(self):
        start_of_month = timezone.localdate().replace(day=1)
        for day, amount in ((0, "10.00"), (1, "15.00")):
            Expense.objects.create(
                user=self.user,
                description="Groceries",
                date=start_of_month + datetime.timedelta(days=day),
                amount=Decimal(amount),
                category=self.food,
            )
        Expense.objects.create(
            user=self.other_user,
            description="Groceries",
            date=start_of_month,
            amount=Decimal("99.00"),
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:dashboard"))

        self.assertEqual(
            response.context["cat_day_rows"],
            [
                {"category": "Food", "total": Decimal("25.00")},
                {"category": "Travel", "total": Decimal("0")},
            ],
        )

    def test_dashboard_shows_a_tile_per_category_with_its_month_total(self):
        Expense.objects.create(
            user=self.user,
            description="Groceries",
            date=timezone.localdate(),
            amount=Decimal("12.50"),
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:dashboard"))

        self.assertContains(
            response,
            '<div class="category-total"><dt>Food</dt><dd>12.50</dd></div>',
            html=True,
        )
        self.assertContains(
            response,
            '<div class="category-total"><dt>Travel</dt><dd>0.00</dd></div>',
            html=True,
        )

    def test_dashboard_counts_only_users_share_of_shared_expenses(self):
        today = timezone.localdate()
        dinner = Expense.objects.create(
            user=self.user,
            description="Dinner",
            date=today,
            amount=Decimal("90.00"),
            category=self.food,
        )
        Debt.objects.create(
            expense=dinner,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("60.00"),
        )
        taxi = Expense.objects.create(
            user=self.user,
            description="Taxi",
            date=today,
            amount=Decimal("15.00"),
            category=self.travel,
        )
        Debt.objects.create(
            expense=taxi,
            person=Person.objects.create(user=self.user, name="Dave"),
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("15.00"),
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:dashboard"))

        self.assertEqual(response.context["month_total"], Decimal("45.00"))
        self.assertEqual(response.context["ytd_total"], Decimal("45.00"))
        self.assertEqual(
            response.context["cat_day_rows"],
            [
                {"category": "Food", "total": Decimal("30.00")},
                {"category": "Travel", "total": Decimal("15.00")},
            ],
        )

    def test_logged_in_user_can_create_year_goal_for_themself(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:add_year_goal"),
            data={
                "year": "2026",
                "amount": "1200.00",
            },
        )

        self.assertRedirects(response, reverse("money_app:dashboard"))
        year_goal = YearGoal.objects.get(year=2026)
        self.assertEqual(year_goal.user, self.user)
        self.assertEqual(year_goal.amount, Decimal("1200.00"))

    def test_add_year_goal_updates_existing_goal_for_same_user_and_year(self):
        existing_goal = YearGoal.objects.create(
            user=self.user,
            year=2026,
            amount=Decimal("1200.00"),
        )
        other_users_goal = YearGoal.objects.create(
            user=self.other_user,
            year=2026,
            amount=Decimal("9999.00"),
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.post(
            reverse("money_app:add_year_goal"),
            data={
                "year": "2026",
                "amount": "2400.00",
            },
        )

        self.assertRedirects(response, reverse("money_app:dashboard"))
        existing_goal.refresh_from_db()
        other_users_goal.refresh_from_db()
        self.assertEqual(existing_goal.amount, Decimal("2400.00"))
        self.assertEqual(other_users_goal.amount, Decimal("9999.00"))
        self.assertEqual(YearGoal.objects.filter(user=self.user, year=2026).count(), 1)

    def test_year_goals_requires_login(self):
        response = self.client.get(reverse("money_app:year_goals"))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('money_app:year_goals')}",
        )

    def test_year_goals_show_logged_in_users_goals_with_yearly_expenses(self):
        YearGoal.objects.create(
            user=self.user,
            year=2026,
            amount=Decimal("1200.00"),
        )
        YearGoal.objects.create(
            user=self.user,
            year=2025,
            amount=Decimal("600.00"),
        )
        YearGoal.objects.create(
            user=self.other_user,
            year=2026,
            amount=Decimal("9999.00"),
        )
        Expense.objects.create(
            user=self.user,
            description="Rent",
            date=datetime.date(2026, 1, 10),
            amount=Decimal("200.00"),
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Groceries",
            date=datetime.date(2026, 2, 10),
            amount=Decimal("100.00"),
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Trip",
            date=datetime.date(2025, 6, 10),
            amount=Decimal("700.00"),
            category=self.travel,
        )
        Expense.objects.create(
            user=self.other_user,
            description="Private",
            date=datetime.date(2026, 1, 10),
            amount=Decimal("888.00"),
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:year_goals"))

        goal_rows = response.context["goal_rows"]
        self.assertEqual([row["year"] for row in goal_rows], [2026, 2025])
        self.assertEqual(goal_rows[0]["total_spent"], Decimal("300.00"))
        self.assertEqual(goal_rows[0]["percent"], "25")
        self.assertEqual(goal_rows[0]["progress_width"], "25")
        self.assertEqual(goal_rows[1]["total_spent"], Decimal("700.00"))
        self.assertEqual(goal_rows[1]["percent"], "116.67")
        self.assertEqual(goal_rows[1]["progress_width"], "100")
        self.assertTrue(goal_rows[1]["is_over"])
        self.assertContains(response, "300.00 spent of 1200.00")
        self.assertContains(response, "700.00 spent of 600.00")
        self.assertContains(response, "116.67% used")
        self.assertNotContains(response, "9999.00")
        self.assertNotContains(response, "888.00")

    def test_year_goals_count_only_users_share_of_shared_expenses(self):
        YearGoal.objects.create(user=self.user, year=2026, amount=Decimal("1000.00"))
        trip = Expense.objects.create(
            user=self.user,
            description="Trip",
            date=datetime.date(2026, 3, 1),
            amount=Decimal("300.00"),
            category=self.travel,
        )
        Debt.objects.create(
            expense=trip,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("200.00"),
        ).pay_off(datetime.date(2026, 3, 10))

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:year_goals"))

        self.assertEqual(
            response.context["goal_rows"][0]["total_spent"], Decimal("100.00")
        )

    def test_year_goals_are_paged(self):
        for year in range(2000, 2027):
            YearGoal.objects.create(user=self.user, year=year, amount=Decimal("1.00"))
        YearGoal.objects.create(user=self.other_user, year=1999, amount=Decimal("1.00"))

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:year_goals"), {"page": "2"})

        self.assertEqual(
            [row["year"] for row in response.context["goal_rows"]], [2001, 2000]
        )
        self.assertContains(response, "Page 2 of 2")
        self.assertNotContains(response, "1999")

    def test_transaction_lists_show_25_per_page(self):
        for model, category_type, url_name in (
            (Expense, Category.Type.EXPENSE, "money_app:expenses"),
            (Income, Category.Type.INCOME, "money_app:incomes"),
            (Investment, Category.Type.INVESTMENT, "money_app:investments"),
        ):
            with self.subTest(url_name=url_name):
                category = Category.objects.create(
                    name=f"{url_name} category", type=category_type
                )
                for day in range(1, 27):
                    model.objects.create(
                        user=self.user,
                        description=f"Item {day}",
                        date=datetime.date(2026, 1, day),
                        amount=Decimal("1.00"),
                        category=category,
                    )
                model.objects.create(
                    user=self.other_user,
                    description="Private",
                    amount=Decimal("1.00"),
                    category=category,
                )

                self.client.login(username="alice", password="secret123")
                first = self.client.get(reverse(url_name))
                second = self.client.get(reverse(url_name), {"page": "2"})

                self.assertEqual(len(first.context["transactions"]), 25)
                self.assertContains(first, "Page 1 of 2")
                self.assertContains(first, "?page=2")
                self.assertEqual(
                    [item.description for item in second.context["transactions"]],
                    ["Item 1"],
                )
                self.assertNotContains(second, "Private")

    def test_expense_page_links_keep_filters_and_sort_links_reset_the_page(self):
        for day in range(1, 28):
            Expense.objects.create(
                user=self.user,
                description=f"Food {day}",
                date=datetime.date(2026, 1, day),
                amount=Decimal("1.00"),
                category=self.food,
            )
        Expense.objects.create(
            user=self.user, description="Flight", amount="1.00", category=self.travel
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:expenses"),
            {"category": self.food.id, "sort": "date_asc", "page": "2"},
        )

        self.assertEqual(
            [item.description for item in response.context["transactions"]],
            ["Food 26", "Food 27"],
        )
        self.assertContains(
            response, f"?category={self.food.id}&amp;sort=date_asc&amp;page=1"
        )
        self.assertEqual(
            response.context["date_sort_query"],
            f"category={self.food.id}&sort=date_desc",
        )

    def test_expense_list_falls_back_to_a_valid_page_for_a_bad_page_number(self):
        Expense.objects.create(
            user=self.user, description="Lunch", amount="1.00", category=self.food
        )

        self.client.login(username="alice", password="secret123")
        for page in ("99", "abc"):
            with self.subTest(page=page):
                response = self.client.get(
                    reverse("money_app:expenses"), {"page": page}
                )

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Lunch")

    def test_analysis_requires_login(self):
        response = self.client.get(reverse("money_app:analysis"))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('money_app:analysis')}",
        )

    def test_analysis_shows_only_logged_in_user_data(self):
        Expense.objects.create(
            user=self.user,
            description="Lunch",
            date=datetime.date(2026, 4, 22),
            amount="20.00",
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Taxi",
            date=datetime.date(2026, 4, 23),
            amount="30.00",
            category=self.travel,
        )
        Expense.objects.create(
            user=self.other_user,
            description="Private other user expense",
            date=datetime.date(2026, 4, 24),
            amount="999.00",
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:analysis"))

        self.assertContains(response, "50")
        self.assertContains(response, "Lunch")
        self.assertContains(response, "Taxi")
        self.assertNotContains(response, "Private other user expense")
        self.assertContains(response, "Food")
        self.assertContains(response, "Travel")

    def test_analysis_formats_totals_and_amounts_to_two_decimal_places(self):
        current_year = datetime.datetime.now().year
        YearGoal.objects.create(
            user=self.user,
            year=current_year,
            amount=Decimal("100.0"),
        )
        Expense.objects.create(
            user=self.user,
            description="Lunch",
            date=datetime.date(current_year, 4, 22),
            amount=Decimal("19.5"),
            category=self.food,
        )
        Expense.objects.create(
            user=self.user,
            description="Dinner",
            date=datetime.date(current_year, 4, 23),
            amount=Decimal("32.125"),
            category=self.travel,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:analysis"))

        self.assertContains(response, "51.63/100.00")
        self.assertContains(response, "Monthly expense totals")
        self.assertContains(response, "51.63")
        self.assertContains(response, "32.13")
        self.assertContains(response, "62.23%")

    def test_analysis_counts_only_users_share_of_shared_expenses(self):
        dinner = Expense.objects.create(
            user=self.user,
            description="Dinner",
            date=datetime.date(2026, 4, 22),
            amount=Decimal("90.00"),
            category=self.food,
        )
        Debt.objects.create(
            expense=dinner,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("60.00"),
        )
        Expense.objects.create(
            user=self.user,
            description="Taxi",
            date=datetime.date(2026, 4, 23),
            amount=Decimal("40.00"),
            category=self.travel,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:analysis"), {"year": "2026"})

        summary = response.context["summary"]
        self.assertEqual(summary["total_spent"], Decimal("70.00"))
        self.assertEqual(summary["average_expense"], Decimal("35.00"))
        self.assertEqual(summary["highest_expense"], Decimal("40.00"))
        self.assertEqual(
            [row["total"] for row in response.context["monthly_totals"]],
            [Decimal("70.00")],
        )
        self.assertEqual(
            [
                (row["category__name"], row["total"])
                for row in response.context["category_breakdown"]
            ],
            [("Travel", Decimal("40.00")), ("Food", Decimal("30.00"))],
        )
        self.assertEqual(
            [
                (expense.description, expense.share)
                for expense in response.context["largest_expenses"]
            ],
            [("Taxi", Decimal("40.00")), ("Dinner", Decimal("30.00"))],
        )

    def test_analysis_can_be_filtered_by_year(self):
        Expense.objects.create(
            user=self.user,
            description="Trip 2026",
            date=datetime.date(2026, 5, 10),
            amount="80.00",
            category=self.travel,
        )
        Expense.objects.create(
            user=self.user,
            description="Trip 2025",
            date=datetime.date(2025, 5, 10),
            amount="40.00",
            category=self.travel,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:analysis"), {"year": "2026"})

        self.assertContains(response, "Trip 2026")
        self.assertNotContains(response, "Trip 2025")
        self.assertContains(response, "80")

    def test_analysis_defaults_to_current_year_but_all_years_can_be_selected(self):
        current_year = timezone.localdate().year
        previous_year = current_year - 1
        Expense.objects.create(
            user=self.user,
            description="Current year expense",
            date=datetime.date(current_year, 5, 10),
            amount="80.00",
            category=self.travel,
        )
        Expense.objects.create(
            user=self.user,
            description="Previous year expense",
            date=datetime.date(previous_year, 5, 10),
            amount="40.00",
            category=self.travel,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:analysis"))

        self.assertEqual(response.context["selected_year"], str(current_year))
        self.assertContains(response, "Current year expense")
        self.assertNotContains(response, "Previous year expense")

        response = self.client.get(reverse("money_app:analysis"), {"year": ""})

        self.assertEqual(response.context["selected_year"], "")
        self.assertContains(response, "Current year expense")
        self.assertContains(response, "Previous year expense")

    def create_analysis_expenses(self):
        for user, description, day, amount, category in (
            (self.user, "March food", datetime.date(2026, 3, 5), "10.00", self.food),
            (self.user, "March trip", datetime.date(2026, 3, 9), "30.00", self.travel),
            (self.user, "April food", datetime.date(2026, 4, 2), "20.00", self.food),
            (self.user, "Old March", datetime.date(2025, 3, 7), "40.00", self.food),
            (self.other_user, "Private", datetime.date(2026, 3, 6), "99.00", self.food),
        ):
            Expense.objects.create(
                user=user,
                description=description,
                date=day,
                amount=Decimal(amount),
                category=category,
            )

    def test_analysis_can_be_filtered_by_month_of_a_year(self):
        self.create_analysis_expenses()

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:analysis"), {"year": "2026", "month": "3"}
        )

        self.assertEqual(response.context["summary"]["total_spent"], Decimal("40.00"))
        self.assertEqual(
            [
                (row["category__name"], row["total"])
                for row in response.context["category_breakdown"]
            ],
            [("Travel", Decimal("30.00")), ("Food", Decimal("10.00"))],
        )
        self.assertEqual(
            [expense.description for expense in response.context["largest_expenses"]],
            ["March trip", "March food"],
        )
        # The line chart still shows every month of the year.
        self.assertEqual(
            [
                (row["month"], row["total"])
                for row in response.context["monthly_totals"]
            ],
            [
                (datetime.date(2026, 3, 1), Decimal("40.00")),
                (datetime.date(2026, 4, 1), Decimal("20.00")),
            ],
        )
        self.assertEqual(response.context["selected_month"], "3")
        self.assertContains(response, '<option value="3" selected>March</option>')
        self.assertNotContains(response, "Private")

    def test_analysis_month_with_all_years_shows_that_month_of_every_year(self):
        self.create_analysis_expenses()

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:analysis"), {"year": "", "month": "3"}
        )

        self.assertEqual(response.context["summary"]["total_spent"], Decimal("80.00"))
        self.assertEqual(response.context["summary"]["total_expenses"], 3)
        self.assertEqual(
            [expense.description for expense in response.context["largest_expenses"]],
            ["Old March", "March trip", "March food"],
        )

    def test_analysis_compares_a_month_with_the_monthly_goal(self):
        self.create_analysis_expenses()
        YearGoal.objects.create(user=self.user, year=2026, amount=Decimal("1200.00"))
        YearGoal.objects.create(
            user=self.other_user, year=2026, amount=Decimal("9999.00")
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:analysis"), {"year": "2026", "month": "3"}
        )

        self.assertEqual(response.context["goal_amount"], Decimal("100.00"))
        self.assertContains(response, "Total spent/monthly goal")
        self.assertContains(response, "40.00/100.00")

        response = self.client.get(reverse("money_app:analysis"), {"year": "2026"})

        self.assertEqual(response.context["goal_amount"], Decimal("1200.00"))
        self.assertContains(response, "Total spent/yearly goal")
        self.assertContains(response, "60.00/1200.00")

    def test_analysis_shows_no_goal_when_all_years_are_selected(self):
        self.create_analysis_expenses()
        YearGoal.objects.create(
            user=self.user,
            year=timezone.localdate().year,
            amount=Decimal("1200.00"),
        )

        self.client.login(username="alice", password="secret123")
        for params in ({"year": ""}, {"year": "", "month": "3"}):
            with self.subTest(params=params):
                response = self.client.get(reverse("money_app:analysis"), params)

                self.assertIsNone(response.context["goal_amount"])
                self.assertNotContains(response, "Total spent/")
                self.assertNotContains(response, "/1200.00")
                self.assertNotContains(response, "/100.00")

    def test_analysis_excluded_categories_are_left_out_of_every_figure(self):
        self.create_analysis_expenses()
        education = Category.objects.create(name="Education")
        Expense.objects.create(
            user=self.user,
            description="Course",
            date=datetime.date(2026, 4, 20),
            amount=Decimal("500.00"),
            category=education,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:analysis"),
            {"year": "2026", "exclude": [education.id, self.travel.id]},
        )

        summary = response.context["summary"]
        self.assertEqual(summary["total_spent"], Decimal("30.00"))
        self.assertEqual(summary["highest_expense"], Decimal("20.00"))
        self.assertEqual(summary["total_expenses"], 2)
        self.assertEqual(
            [row["total"] for row in response.context["monthly_totals"]],
            [Decimal("10.00"), Decimal("20.00")],
        )
        self.assertEqual(
            [row["category__name"] for row in response.context["category_breakdown"]],
            ["Food"],
        )
        self.assertEqual(
            [expense.description for expense in response.context["largest_expenses"]],
            ["April food", "March food"],
        )
        self.assertEqual(
            response.context["excluded_categories"],
            [str(education.id), str(self.travel.id)],
        )
        self.assertContains(response, "Exclude (2)")
        self.assertContains(response, "Leaving out Education, Travel.")

    def test_analysis_ignores_invalid_month_and_excluded_categories(self):
        self.create_analysis_expenses()
        salary = Category.objects.create(name="Salary", type=Category.Type.INCOME)

        self.client.login(username="alice", password="secret123")
        for month in ("13", "0", "abc"):
            with self.subTest(month=month):
                response = self.client.get(
                    reverse("money_app:analysis"),
                    {
                        "year": "2026",
                        "month": month,
                        "exclude": ["999999", "abc", str(salary.id)],
                    },
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["selected_month"], "")
                self.assertEqual(response.context["excluded_categories"], [])
                self.assertEqual(
                    response.context["summary"]["total_spent"], Decimal("60.00")
                )

    def test_logged_in_user_creates_expense_for_themself(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:add_expense"),
            data={
                "description": "Groceries",
                "date": "2026-04-22",
                "amount": "49.95",
                "category": self.food.pk,
                **debt_formset_data(),
            },
        )

        self.assertRedirects(response, reverse("money_app:expenses"))
        expense = Expense.objects.get(description="Groceries")
        self.assertEqual(expense.user, self.user)
        self.assertEqual(expense.date, datetime.date(2026, 4, 22))

    def test_add_expense_page_shows_tag_input(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:add_expense"))

        self.assertContains(response, "Tags")
        self.assertContains(response, "expense-tag-input")

    def test_logged_in_user_can_create_expense_with_existing_and_new_tags(self):
        ExpenseTag.objects.create(user=self.user, name="Coffee")

        self.client.login(username="alice", password="secret123")
        response = self.client.post(
            reverse("money_app:add_expense"),
            data={
                "description": "Brunch",
                "date": "2026-04-22",
                "amount": "21.50",
                "category": self.food.pk,
                "tags": json.dumps(["coffee", "Weekend"]),
                **debt_formset_data(),
            },
        )

        self.assertRedirects(response, reverse("money_app:expenses"))

        expense = Expense.objects.get(description="Brunch")
        self.assertCountEqual(
            expense.tags.values_list("name", flat=True),
            ["Coffee", "Weekend"],
        )
        self.assertEqual(ExpenseTag.objects.filter(user=self.user).count(), 2)

    def test_logged_in_user_can_update_expense_tags(self):
        expense = Expense.objects.create(
            user=self.user,
            description="Lunch",
            date=datetime.date(2026, 4, 22),
            amount="19.50",
            category=self.food,
        )
        expense.tags.add(ExpenseTag.objects.create(user=self.user, name="Weekday"))
        ExpenseTag.objects.create(user=self.user, name="Coffee")

        self.client.login(username="alice", password="secret123")
        response = self.client.post(
            reverse("money_app:edit_expense", args=[expense.id]),
            data={
                "description": "Lunch",
                "date": "2026-04-22",
                "amount": "19.50",
                "category": self.food.pk,
                "tags": json.dumps(["coffee"]),
                **debt_formset_data(),
            },
        )

        self.assertRedirects(response, reverse("money_app:expenses"))

        expense.refresh_from_db()
        self.assertCountEqual(expense.tags.values_list("name", flat=True), ["Coffee"])

    def test_add_expense_page_shows_shared_with_section(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:add_expense"))

        self.assertContains(response, "Shared with")
        self.assertContains(response, 'id="debt-row-template"')

    def test_logged_in_user_can_create_expense_shared_with_people(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:add_expense"),
            data={
                "description": "Dinner",
                "date": "2026-04-22",
                "amount": "60.00",
                "category": self.food.pk,
                **debt_formset_data(
                    {
                        "direction": Debt.Direction.OWED_TO_ME,
                        "person_name": "Carol",
                        "amount": "20.00",
                    },
                    {
                        "direction": Debt.Direction.OWED_TO_ME,
                        "person_name": "Dave",
                        "amount": "20.00",
                        "paid": "on",
                    },
                ),
            },
        )

        self.assertRedirects(response, reverse("money_app:expenses"))
        expense = Expense.objects.get(description="Dinner")
        self.assertEqual(
            [
                (debt.person.name, debt.person.user, debt.amount, debt.is_settled)
                for debt in expense.debts.all()
            ],
            [
                ("Carol", self.user, Decimal("20.00"), False),
                ("Dave", self.user, Decimal("20.00"), True),
            ],
        )

    def test_add_expense_with_too_large_debts_saves_nothing(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:add_expense"),
            data={
                "description": "Dinner",
                "date": "2026-04-22",
                "amount": "60.00",
                "category": self.food.pk,
                **debt_formset_data(
                    {
                        "direction": Debt.Direction.OWED_TO_ME,
                        "person_name": "Carol",
                        "amount": "80.00",
                    },
                ),
            },
        )

        self.assertContains(
            response, "People can&#x27;t owe you more than the expense amount."
        )
        self.assertFalse(Expense.objects.filter(description="Dinner").exists())
        self.assertFalse(Person.objects.exists())

    def test_edit_expense_page_shows_its_debts_and_only_the_users_people(self):
        expense = Expense.objects.create(
            user=self.user,
            description="Dinner",
            amount=Decimal("60.00"),
            category=self.food,
        )
        Debt.objects.create(
            expense=expense,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("20.00"),
        )
        Person.objects.create(user=self.other_user, name="Mallory")

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:edit_expense", args=[expense.id]))

        self.assertContains(response, 'value="Carol"')
        self.assertContains(response, 'value="20.00"')
        self.assertNotContains(response, "Mallory")

    def test_edit_expense_page_shows_what_was_paid_back_on_its_debts(self):
        expense = Expense.objects.create(
            user=self.user,
            description="Dinner",
            amount=Decimal("60.00"),
            category=self.food,
        )
        debt = Debt.objects.create(
            expense=expense,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("20.00"),
        )
        debt.repayments.create(amount=Decimal("5.00"))

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:edit_expense", args=[expense.id]))

        self.assertContains(response, "5.00 paid back so far.")
        self.assertContains(response, reverse("money_app:debt_detail", args=[debt.id]))

    def test_user_cannot_change_another_users_debt_through_their_expense(self):
        own_expense = Expense.objects.create(
            user=self.user,
            description="Lunch",
            amount=Decimal("20.00"),
            category=self.food,
        )
        other_debt = Debt.objects.create(
            expense=Expense.objects.create(
                user=self.other_user,
                description="Dinner",
                amount=Decimal("50.00"),
                category=self.food,
            ),
            person=Person.objects.create(user=self.other_user, name="Mallory"),
            amount=Decimal("25.00"),
        )
        row = {
            "id": str(other_debt.pk),
            "direction": Debt.Direction.OWED_TO_ME,
            "person_name": "Mallory",
            "amount": "1.00",
            "paid": "on",
        }
        expense_data = {
            "description": "Lunch",
            "date": "2026-04-22",
            "amount": "20.00",
            "category": self.food.pk,
        }

        self.client.login(username="alice", password="secret123")
        for tampered_row in (row, {**row, "DELETE": "on"}):
            with self.subTest(delete="DELETE" in tampered_row):
                self.client.post(
                    reverse("money_app:edit_expense", args=[own_expense.id]),
                    data={
                        **expense_data,
                        **debt_formset_data(tampered_row, initial_forms=1),
                    },
                )

                other_debt.refresh_from_db()
                self.assertEqual(other_debt.expense.user, self.other_user)
                self.assertEqual(other_debt.amount, Decimal("25.00"))
                self.assertIsNone(other_debt.settled_on)
                self.assertFalse(own_expense.debts.exists())

    def test_expenses_list_shows_who_owes_what(self):
        expense = Expense.objects.create(
            user=self.user,
            description="Dinner",
            amount=Decimal("60.00"),
            category=self.food,
        )
        Debt.objects.create(
            expense=expense,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("20.00"),
        )
        Debt.objects.create(
            expense=expense,
            person=Person.objects.create(user=self.user, name="Dave"),
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("5.00"),
        ).pay_off()
        Debt.objects.create(
            expense=expense,
            person=Person.objects.create(user=self.user, name="Erin"),
            amount=Decimal("10.00"),
        ).repayments.create(amount=Decimal("6.00"))

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:expenses"))

        self.assertContains(response, "Owed by Carol 20.00")
        self.assertNotContains(response, "Owed by Carol 20.00 (")
        self.assertContains(response, "Owed to Dave 5.00 (paid)")
        self.assertContains(response, "Owed by Erin 10.00 (4.00 left)")

    def test_expenses_list_shows_users_share_of_shared_expenses(self):
        dinner = Expense.objects.create(
            user=self.user,
            description="Dinner",
            amount=Decimal("60.00"),
            category=self.food,
        )
        Debt.objects.create(
            expense=dinner,
            person=Person.objects.create(user=self.user, name="Carol"),
            amount=Decimal("20.00"),
        )
        Expense.objects.create(
            user=self.user,
            description="Solo lunch",
            amount=Decimal("12.00"),
            category=self.food,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:expenses"))

        self.assertContains(response, "Your share 40.00", count=1)
        self.assertContains(response, "Your share", count=1)

    def test_expenses_does_not_show_category_creation_ui(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:expenses"))

        self.assertNotContains(response, "Add a category")
        self.assertNotContains(response, "Available categories")
        self.assertNotContains(response, "Save category")


class AuthenticatedDebtViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="secret123")
        self.other_user = User.objects.create_user(username="bob", password="secret123")
        self.food = Category.objects.create(name="Food")
        self.family = Category.objects.create(name="Family", type=Category.Type.INCOME)

    def create_debt(
        self,
        user,
        person_name,
        amount,
        direction=Debt.Direction.OWED_TO_ME,
        settled_on=None,
        description="Dinner",
        date=None,
        category=None,
        transaction_model=Expense,
    ):
        person, _ = Person.objects.get_or_create(
            user=user,
            normalized_name=person_name.casefold(),
            defaults={"name": person_name},
        )
        transaction = transaction_model.objects.create(
            user=user,
            description=description,
            date=date or timezone.localdate(),
            amount=Decimal("100.00"),
            category=category or self.food,
        )
        debt = Debt.objects.create(
            **{transaction_model._meta.model_name: transaction},
            person=person,
            direction=direction,
            amount=Decimal(amount),
        )
        if settled_on is not None:
            debt.pay_off(settled_on)
        return debt

    def create_income_debt(self, user, person_name, amount, **kwargs):
        """A debt the user owes on an income: money someone lent them."""
        return self.create_debt(
            user,
            person_name,
            amount,
            direction=Debt.Direction.OWED_BY_ME,
            transaction_model=Income,
            **{"description": "Loan", "category": self.family, **kwargs},
        )

    def test_debt_views_require_login(self):
        debt = self.create_debt(self.user, "Carol", "30.00")
        repayment = debt.repayments.create(amount=Decimal("10.00"))

        for url, method in (
            (reverse("money_app:debts"), self.client.get),
            (reverse("money_app:debt_detail", args=[debt.id]), self.client.get),
            (reverse("money_app:debt_detail", args=[debt.id]), self.client.post),
            (
                reverse("money_app:delete_repayment", args=[debt.id, repayment.id]),
                self.client.post,
            ),
            (reverse("money_app:settle_debt", args=[debt.id]), self.client.post),
            (reverse("money_app:reopen_debt", args=[debt.id]), self.client.post),
        ):
            with self.subTest(url=url):
                self.assertRedirects(method(url), f"{reverse('login')}?next={url}")

    def test_navigation_links_to_debts(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:dashboard"))

        self.assertContains(response, reverse("money_app:debts"))

    def test_debts_shows_totals_and_balances_of_the_users_open_debts(self):
        self.create_debt(self.user, "Carol", "30.00")
        self.create_debt(
            self.user, "Carol", "10.00", direction=Debt.Direction.OWED_BY_ME
        )
        self.create_debt(
            self.user, "Dave", "14.50", direction=Debt.Direction.OWED_BY_ME
        )
        self.create_debt(self.user, "Erin", "5.00", settled_on=timezone.localdate())
        self.create_debt(self.other_user, "Mallory", "99.00", description="Secret")

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:debts"))

        self.assertEqual(
            response.context["totals"],
            {"owed_to_me": Decimal("30.00"), "owed_by_me": Decimal("24.50")},
        )
        self.assertEqual(
            [
                (row["person__name"], row["net"], row["they_owe_me"])
                for row in response.context["balances"]
            ],
            [("Carol", Decimal("20.00"), True), ("Dave", Decimal("14.50"), False)],
        )
        self.assertEqual(
            [debt.person.name for debt in response.context["settled_debts"]],
            ["Erin"],
        )
        self.assertContains(response, "Carol owes you")
        self.assertContains(response, "You owe Dave")
        self.assertContains(response, "Erin paid you")
        self.assertNotContains(response, "Mallory")
        self.assertNotContains(response, "Secret")

    def test_debts_totals_and_balances_count_only_what_is_left_to_pay(self):
        expense_debt = self.create_debt(self.user, "Carol", "30.00")
        expense_debt.repayments.create(amount=Decimal("12.50"))
        self.create_income_debt(self.user, "Carol", "100.00").repayments.create(
            amount=Decimal("40.00")
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:debts"))

        self.assertEqual(
            response.context["totals"],
            {"owed_to_me": Decimal("17.50"), "owed_by_me": Decimal("60.00")},
        )
        self.assertEqual(
            [
                (row["person__name"], row["net"], row["they_owe_me"])
                for row in response.context["balances"]
            ],
            [("Carol", Decimal("42.50"), False)],
        )
        self.assertContains(response, "of 30.00")
        self.assertContains(response, "of 100.00")
        self.assertContains(
            response, reverse("money_app:debt_detail", args=[expense_debt.id])
        )

    def test_user_can_settle_and_reopen_their_debt(self):
        debt = self.create_debt(self.user, "Carol", "30.00")
        self.client.login(username="alice", password="secret123")

        response = self.client.post(reverse("money_app:settle_debt", args=[debt.id]))

        self.assertRedirects(response, reverse("money_app:debts"))
        debt.refresh_from_db()
        self.assertEqual(debt.settled_on, timezone.localdate())

        response = self.client.post(reverse("money_app:reopen_debt", args=[debt.id]))

        self.assertRedirects(response, reverse("money_app:debts"))
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

    def test_mark_as_paid_repays_what_is_left_and_undo_removes_only_that(self):
        debt = self.create_debt(self.user, "Carol", "30.00")
        debt.repayments.create(amount=Decimal("10.00"), date=datetime.date(2026, 2, 1))
        february = (datetime.date(2026, 2, 1), Decimal("10.00"))
        self.client.login(username="alice", password="secret123")

        self.client.post(reverse("money_app:settle_debt", args=[debt.id]))

        self.assertEqual(
            list(debt.repayments.values_list("date", "amount")),
            [(timezone.localdate(), Decimal("20.00")), february],
        )

        self.client.post(reverse("money_app:reopen_debt", args=[debt.id]))

        self.assertEqual(
            list(debt.repayments.values_list("date", "amount")), [february]
        )
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

        # Undo on a debt that is open already leaves its repayments alone.
        self.client.post(reverse("money_app:reopen_debt", args=[debt.id]))

        self.assertEqual(
            list(debt.repayments.values_list("date", "amount")), [february]
        )

    def test_user_cannot_settle_or_reopen_another_users_debt(self):
        open_debt = self.create_debt(self.other_user, "Mallory", "30.00")
        settled_debt = self.create_debt(
            self.other_user, "Mallory", "10.00", settled_on=datetime.date(2026, 1, 5)
        )
        self.client.login(username="alice", password="secret123")

        for url_name, debt in (
            ("money_app:settle_debt", open_debt),
            ("money_app:reopen_debt", settled_debt),
        ):
            with self.subTest(url_name=url_name):
                response = self.client.post(reverse(url_name, args=[debt.id]))
                self.assertEqual(response.status_code, 404)

        open_debt.refresh_from_db()
        settled_debt.refresh_from_db()
        self.assertIsNone(open_debt.settled_on)
        self.assertEqual(settled_debt.settled_on, datetime.date(2026, 1, 5))

    def test_settle_debt_get_does_not_change_it(self):
        debt = self.create_debt(self.user, "Carol", "30.00")
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:settle_debt", args=[debt.id]))

        self.assertRedirects(response, reverse("money_app:debts"))
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

    def test_settling_a_debt_does_not_change_spending_totals(self):
        debt = self.create_debt(self.user, "Carol", "30.00")
        self.client.login(username="alice", password="secret123")

        before = self.client.get(reverse("money_app:dashboard"))
        self.client.post(reverse("money_app:settle_debt", args=[debt.id]))
        after = self.client.get(reverse("money_app:dashboard"))

        self.assertEqual(before.context["month_total"], Decimal("70.00"))
        self.assertEqual(after.context["month_total"], Decimal("70.00"))

    def test_repayments_do_not_change_statistics(self):
        expense_debt = self.create_debt(self.user, "Carol", "30.00")
        income_debt = self.create_income_debt(self.user, "Carol", "60.00")
        self.client.login(username="alice", password="secret123")

        before = self.client.get(reverse("money_app:dashboard")).context
        expense_debt.repayments.create(amount=Decimal("10.00"))
        income_debt.repayments.create(amount=Decimal("25.00"))
        after = self.client.get(reverse("money_app:dashboard")).context

        for key, share in (
            ("month_total", Decimal("70.00")),
            ("ytd_income", Decimal("40.00")),
        ):
            with self.subTest(key=key):
                self.assertEqual(before[key], share)
                self.assertEqual(after[key], share)

    def test_debt_page_shows_the_debt_and_its_repayments(self):
        debt = self.create_debt(self.user, "Carol", "30.00", description="Concert")
        debt.repayments.create(amount=Decimal("10.00"), date=datetime.date(2026, 2, 1))
        debt.repayments.create(amount=Decimal("5.00"), date=datetime.date(2026, 3, 1))

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:debt_detail", args=[debt.id]))

        self.assertContains(response, "Carol owes you")
        self.assertContains(
            response, reverse("money_app:edit_expense", args=[debt.expense.id])
        )
        self.assertEqual(
            (response.context["debt"].repaid, response.context["debt"].remaining),
            (Decimal("15.00"), Decimal("15.00")),
        )
        self.assertEqual(
            [
                (repayment.date, repayment.amount)
                for repayment in response.context["repayments"]
            ],
            [
                (datetime.date(2026, 3, 1), Decimal("5.00")),
                (datetime.date(2026, 2, 1), Decimal("10.00")),
            ],
        )
        self.assertContains(response, 'placeholder="15.00"')

    def test_user_can_add_repayments_until_the_debt_is_settled(self):
        debt = self.create_income_debt(self.user, "Carol", "100.00")
        url = reverse("money_app:debt_detail", args=[debt.id])
        self.client.login(username="alice", password="secret123")

        response = self.client.post(url, {"amount": "60.00", "date": "2026-09-01"})

        self.assertRedirects(response, url)
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

        self.client.post(url, {"amount": "40.00", "date": "2026-10-01"})

        debt.refresh_from_db()
        self.assertEqual(debt.settled_on, datetime.date(2026, 10, 1))
        response = self.client.get(url)
        self.assertContains(response, "You paid Carol")
        self.assertContains(response, "Paid back in full on")
        self.assertNotContains(response, "Add payment")

    def test_debt_page_rejects_a_repayment_above_what_is_left(self):
        debt = self.create_debt(self.user, "Carol", "30.00")
        debt.repayments.create(amount=Decimal("10.00"))
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:debt_detail", args=[debt.id]),
            {"amount": "20.01", "date": "2026-10-01"},
        )

        self.assertContains(response, "Only 20.00 is left to pay.")
        self.assertEqual(debt.repayments.count(), 1)

    def test_user_can_delete_a_repayment_which_reopens_the_debt(self):
        debt = self.create_debt(
            self.user, "Carol", "30.00", settled_on=datetime.date(2026, 2, 1)
        )
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse(
                "money_app:delete_repayment", args=[debt.id, debt.repayments.get().id]
            )
        )

        self.assertRedirects(response, reverse("money_app:debt_detail", args=[debt.id]))
        self.assertFalse(debt.repayments.exists())
        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

    def test_delete_repayment_get_does_not_change_it(self):
        debt = self.create_debt(
            self.user, "Carol", "30.00", settled_on=datetime.date(2026, 2, 1)
        )
        self.client.login(username="alice", password="secret123")

        response = self.client.get(
            reverse(
                "money_app:delete_repayment", args=[debt.id, debt.repayments.get().id]
            )
        )

        self.assertRedirects(response, reverse("money_app:debt_detail", args=[debt.id]))
        self.assertTrue(debt.repayments.exists())

    def test_user_cannot_see_or_change_another_users_debt_or_repayments(self):
        other_debt = self.create_debt(self.other_user, "Mallory", "30.00")
        other_repayment = other_debt.repayments.create(amount=Decimal("10.00"))
        own_debt = self.create_debt(self.user, "Carol", "30.00")
        self.client.login(username="alice", password="secret123")

        for method, url, data in (
            (
                self.client.get,
                reverse("money_app:debt_detail", args=[other_debt.id]),
                {},
            ),
            (
                self.client.post,
                reverse("money_app:debt_detail", args=[other_debt.id]),
                {"amount": "5.00", "date": "2026-10-01"},
            ),
            (
                self.client.post,
                reverse(
                    "money_app:delete_repayment",
                    args=[other_debt.id, other_repayment.id],
                ),
                {},
            ),
            # Their repayment, reached through one of the user's own debts.
            (
                self.client.post,
                reverse(
                    "money_app:delete_repayment", args=[own_debt.id, other_repayment.id]
                ),
                {},
            ),
        ):
            with self.subTest(url=url, method=method.__name__):
                self.assertEqual(method(url, data).status_code, 404)

        self.assertEqual(
            list(other_debt.repayments.values_list("amount", flat=True)),
            [Decimal("10.00")],
        )
        self.assertFalse(own_debt.repayments.exists())

    def test_debts_page_without_debts_shows_no_filters(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:debts"))

        self.assertContains(response, "No open debts.")
        self.assertNotContains(response, 'class="filter-bar"')

    def test_debts_filters_both_lists_by_person_and_direction_but_not_totals(self):
        self.create_debt(self.user, "Carol", "30.00", description="Carol open")
        self.create_debt(
            self.user,
            "Carol",
            "8.00",
            direction=Debt.Direction.OWED_BY_ME,
            description="Carol lent",
        )
        self.create_debt(
            self.user,
            "Carol",
            "12.00",
            settled_on=datetime.date(2026, 5, 2),
            description="Carol settled",
        )
        self.create_debt(self.user, "Dave", "50.00", description="Dave open")
        self.create_debt(
            self.user,
            "Dave",
            "20.00",
            settled_on=datetime.date(2026, 6, 1),
            description="Dave settled",
        )
        carol = Person.objects.get(user=self.user, name="Carol")

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:debts"),
            {"person": [carol.id], "direction": Debt.Direction.OWED_TO_ME},
        )

        self.assertEqual(
            [debt.expense.description for debt in response.context["open_debts"]],
            ["Carol open"],
        )
        self.assertEqual(
            [debt.expense.description for debt in response.context["settled_debts"]],
            ["Carol settled"],
        )
        self.assertEqual(
            response.context["totals"],
            {"owed_to_me": Decimal("80.00"), "owed_by_me": Decimal("8.00")},
        )
        self.assertEqual(
            [row["person__name"] for row in response.context["balances"]],
            ["Carol", "Dave"],
        )
        self.assertContains(response, "Clear filters")

    def test_debts_filters_by_expense_date_amount_and_category(self):
        travel = Category.objects.create(name="Travel")
        self.create_debt(
            self.user,
            "Carol",
            "30.00",
            date=datetime.date(2026, 3, 14),
            description="March dinner",
        )
        self.create_debt(
            self.user,
            "Carol",
            "5.00",
            date=datetime.date(2026, 3, 20),
            description="March coffee",
        )
        self.create_debt(
            self.user,
            "Carol",
            "40.00",
            date=datetime.date(2026, 3, 22),
            category=travel,
            description="March train",
        )
        self.create_debt(
            self.user,
            "Carol",
            "35.00",
            date=datetime.date(2025, 3, 14),
            description="Last year's dinner",
        )

        self.client.login(username="alice", password="secret123")
        for params, expected in (
            ({"date": "2026-03-14"}, ["March dinner"]),
            (
                {"month_year": "2026-03", "amount_min": "10"},
                ["March train", "March dinner"],
            ),
            ({"year": "2026", "amount_max": "10"}, ["March coffee"]),
            (
                {"year": "2026", "category": str(self.food.id)},
                ["March coffee", "March dinner"],
            ),
        ):
            with self.subTest(params=params):
                response = self.client.get(reverse("money_app:debts"), params)

                self.assertEqual(
                    [
                        debt.expense.description
                        for debt in response.context["open_debts"]
                    ],
                    expected,
                )

    def test_debts_ignores_invalid_filters_and_other_users_people(self):
        self.create_debt(self.user, "Carol", "30.00")
        stranger = Person.objects.create(user=self.other_user, name="Mallory")

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:debts"),
            {
                "date": "2026-02-30",
                "month_year": "0000-01",
                "year": "0",
                "person": [str(stranger.id), "abc"],
                "direction": "sideways",
                "amount_min": "Infinity",
                "amount_max": "lots",
                "category": "999999",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["has_active_filters"])
        self.assertEqual(len(response.context["open_debts"]), 1)
        self.assertNotContains(response, "Mallory")

    def test_open_and_settled_debts_page_separately_and_keep_filters(self):
        for day in range(1, 27):
            self.create_debt(
                self.user,
                "Carol",
                "1.00",
                settled_on=datetime.date(2026, 1, day),
                description=f"Settled {day}",
            )
        for day in range(1, 27):
            self.create_debt(
                self.user,
                "Carol",
                "1.00",
                date=datetime.date(2026, 1, day),
                description=f"Open {day}",
            )
        self.create_debt(self.user, "Dave", "1.00", description="Dave's")
        carol = Person.objects.get(user=self.user, name="Carol")

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:debts"),
            {"person": [carol.id], "settled_page": "2"},
        )

        open_debts = response.context["open_debts"]
        settled_debts = response.context["settled_debts"]
        self.assertEqual(open_debts.number, 1)
        self.assertEqual(len(open_debts), 25)
        self.assertEqual(open_debts[0].expense.description, "Open 26")
        self.assertEqual(settled_debts.number, 2)
        self.assertEqual(
            [debt.expense.description for debt in settled_debts], ["Settled 1"]
        )
        self.assertNotContains(response, "Dave&#x27;s")
        # The open list's next page keeps the filter and the settled page.
        self.assertContains(
            response, f"?person={carol.id}&amp;settled_page=2&amp;open_page=2"
        )

    def test_debt_payments_are_paged(self):
        debt = self.create_debt(self.user, "Carol", "100.00")
        for day in range(1, 27):
            debt.repayments.create(
                date=datetime.date(2026, 1, day), amount=Decimal("1.00")
            )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(
            reverse("money_app:debt_detail", args=[debt.id]), {"page": "2"}
        )

        self.assertEqual(len(response.context["repayments"]), 1)
        self.assertContains(response, "Page 2 of 2")

    def test_debts_include_the_users_income_debts(self):
        self.create_debt(self.user, "Carol", "30.00")
        loan = self.create_income_debt(
            self.user, "Carol", "100.00", description="Car loan"
        ).income
        self.create_income_debt(
            self.user, "Dave", "50.00", settled_on=timezone.localdate()
        )
        self.create_income_debt(
            self.other_user, "Mallory", "99.00", description="Secret loan"
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:debts"))

        self.assertEqual(
            response.context["totals"],
            {"owed_to_me": Decimal("30.00"), "owed_by_me": Decimal("100.00")},
        )
        self.assertEqual(
            [
                (row["person__name"], row["net"], row["they_owe_me"])
                for row in response.context["balances"]
            ],
            [("Carol", Decimal("70.00"), False)],
        )
        self.assertEqual(
            [debt.transaction.description for debt in response.context["open_debts"]],
            ["Car loan", "Dinner"],
        )
        self.assertContains(response, reverse("money_app:edit_income", args=[loan.id]))
        self.assertContains(response, "You owe Carol")
        self.assertContains(response, "You paid Dave")
        self.assertNotContains(response, "Mallory")
        self.assertNotContains(response, "Secret loan")

    def test_user_can_settle_and_reopen_their_income_debt(self):
        debt = self.create_income_debt(self.user, "Carol", "60.00")
        self.client.login(username="alice", password="secret123")

        self.client.post(reverse("money_app:settle_debt", args=[debt.id]))

        debt.refresh_from_db()
        self.assertEqual(debt.settled_on, timezone.localdate())

        self.client.post(reverse("money_app:reopen_debt", args=[debt.id]))

        debt.refresh_from_db()
        self.assertIsNone(debt.settled_on)

    def test_user_cannot_settle_or_reopen_another_users_income_debt(self):
        open_debt = self.create_income_debt(self.other_user, "Mallory", "30.00")
        settled_debt = self.create_income_debt(
            self.other_user, "Mallory", "10.00", settled_on=datetime.date(2026, 1, 5)
        )
        self.client.login(username="alice", password="secret123")

        for url_name, debt in (
            ("money_app:settle_debt", open_debt),
            ("money_app:reopen_debt", settled_debt),
        ):
            with self.subTest(url_name=url_name):
                response = self.client.post(reverse(url_name, args=[debt.id]))
                self.assertEqual(response.status_code, 404)

        open_debt.refresh_from_db()
        settled_debt.refresh_from_db()
        self.assertIsNone(open_debt.settled_on)
        self.assertEqual(settled_debt.settled_on, datetime.date(2026, 1, 5))

    def test_settling_an_income_debt_does_not_change_income_totals(self):
        debt = self.create_income_debt(self.user, "Carol", "60.00")
        self.client.login(username="alice", password="secret123")

        before = self.client.get(reverse("money_app:dashboard"))
        self.client.post(reverse("money_app:settle_debt", args=[debt.id]))
        after = self.client.get(reverse("money_app:dashboard"))

        self.assertEqual(before.context["ytd_income"], Decimal("40.00"))
        self.assertEqual(after.context["ytd_income"], Decimal("40.00"))

    def test_debts_filter_and_sort_income_debts_by_the_income(self):
        self.create_debt(
            self.user,
            "Carol",
            "30.00",
            date=datetime.date(2026, 3, 14),
            description="March dinner",
        )
        self.create_income_debt(
            self.user,
            "Carol",
            "80.00",
            date=datetime.date(2026, 3, 14),
            description="March loan",
        )
        self.create_income_debt(
            self.user,
            "Carol",
            "40.00",
            date=datetime.date(2025, 3, 14),
            description="Last year's loan",
        )

        self.client.login(username="alice", password="secret123")
        for params, expected in (
            ({}, ["March loan", "March dinner", "Last year's loan"]),
            ({"date": "2026-03-14"}, ["March loan", "March dinner"]),
            ({"month_year": "2025-03"}, ["Last year's loan"]),
            ({"year": "2026", "category": str(self.family.id)}, ["March loan"]),
            ({"category": str(self.food.id)}, ["March dinner"]),
        ):
            with self.subTest(params=params):
                response = self.client.get(reverse("money_app:debts"), params)

                self.assertEqual(
                    [
                        debt.transaction.description
                        for debt in response.context["open_debts"]
                    ],
                    expected,
                )
        self.assertContains(response, '<optgroup label="Expense">')
        self.assertContains(response, '<optgroup label="Income">')


class AuthenticatedIncomeViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alice", password="secret123")
        self.other_user = User.objects.create_user(username="bob", password="secret123")
        self.salary = Category.objects.create(name="Salary", type=Category.Type.INCOME)
        self.family = Category.objects.create(name="Family", type=Category.Type.INCOME)

    def create_loan(self, user, amount, *debts):
        """An income of `user` with a debt they owe for each (person name, amount)."""
        income = Income.objects.create(
            user=user,
            description="Help with the car",
            amount=Decimal(amount),
            category=self.family,
        )
        for person_name, debt_amount in debts:
            Debt.objects.create(
                income=income,
                person=Person.objects.create(user=user, name=person_name),
                direction=Debt.Direction.OWED_BY_ME,
                amount=Decimal(debt_amount),
            )
        return income

    def test_logged_in_user_creates_income_for_themself(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:add_income"),
            data={
                "description": "October salary",
                "date": "2026-10-01",
                "amount": "1500.00",
                "category": self.salary.pk,
                **debt_formset_data(),
            },
        )

        self.assertRedirects(response, reverse("money_app:incomes"))
        self.assertEqual(Income.objects.get().user, self.user)

    def test_add_income_page_shows_lent_by_section_without_a_direction(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.get(reverse("money_app:add_income"))

        self.assertContains(response, "Lent by")
        self.assertContains(response, 'id="debt-row-template"')
        self.assertContains(response, 'name="debts-__prefix__-person_name"')
        self.assertNotContains(response, 'name="debts-__prefix__-direction"')

    def test_logged_in_user_can_create_income_lent_by_people(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:add_income"),
            data={
                "description": "Help with the car",
                "date": "2026-10-01",
                "amount": "1000.00",
                "category": self.family.pk,
                **debt_formset_data(
                    {"person_name": "Mom", "amount": "600.00"},
                    {"person_name": "Dad", "amount": "100.00", "paid": "on"},
                ),
            },
        )

        self.assertRedirects(response, reverse("money_app:incomes"))
        income = Income.objects.get(description="Help with the car")
        self.assertEqual(
            [
                (
                    debt.person.name,
                    debt.person.user,
                    debt.direction,
                    debt.amount,
                    debt.is_settled,
                )
                for debt in income.debts.all()
            ],
            [
                ("Mom", self.user, Debt.Direction.OWED_BY_ME, Decimal("600.00"), False),
                ("Dad", self.user, Debt.Direction.OWED_BY_ME, Decimal("100.00"), True),
            ],
        )

    def test_add_income_with_too_large_debts_saves_nothing(self):
        self.client.login(username="alice", password="secret123")

        response = self.client.post(
            reverse("money_app:add_income"),
            data={
                "description": "Help with the car",
                "date": "2026-10-01",
                "amount": "500.00",
                "category": self.family.pk,
                **debt_formset_data({"person_name": "Mom", "amount": "600.00"}),
            },
        )

        self.assertContains(response, "You can&#x27;t owe more than the income amount.")
        self.assertFalse(Income.objects.exists())
        self.assertFalse(Person.objects.exists())

    def test_edit_income_page_shows_its_debts_and_only_the_users_people(self):
        income = self.create_loan(self.user, "1000.00", ("Mom", "600.00"))
        Person.objects.create(user=self.other_user, name="Mallory")

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:edit_income", args=[income.id]))

        self.assertContains(response, 'value="Mom"')
        self.assertContains(response, 'value="600.00"')
        self.assertNotContains(response, "Mallory")

    def test_user_cannot_change_another_users_debt_through_their_income(self):
        own_income = Income.objects.create(
            user=self.user,
            description="Salary",
            amount=Decimal("1500.00"),
            category=self.salary,
        )
        other_debt = self.create_loan(
            self.other_user, "50.00", ("Mallory", "25.00")
        ).debts.get()
        row = {
            "id": str(other_debt.pk),
            "person_name": "Mallory",
            "amount": "1.00",
            "paid": "on",
        }
        income_data = {
            "description": "Salary",
            "date": "2026-10-01",
            "amount": "1500.00",
            "category": self.salary.pk,
        }

        self.client.login(username="alice", password="secret123")
        for tampered_row in (row, {**row, "DELETE": "on"}):
            with self.subTest(delete="DELETE" in tampered_row):
                self.client.post(
                    reverse("money_app:edit_income", args=[own_income.id]),
                    data={
                        **income_data,
                        **debt_formset_data(tampered_row, initial_forms=1),
                    },
                )

                other_debt.refresh_from_db()
                self.assertEqual(other_debt.income.user, self.other_user)
                self.assertEqual(other_debt.amount, Decimal("25.00"))
                self.assertIsNone(other_debt.settled_on)
                self.assertFalse(own_income.debts.exists())

    def test_incomes_list_shows_who_lent_what_and_users_share(self):
        self.create_loan(self.user, "1000.00", ("Mom", "600.00"))
        Income.objects.create(
            user=self.user,
            description="October salary",
            amount=Decimal("1500.00"),
            category=self.salary,
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:incomes"))

        self.assertContains(response, "Owed to Mom 600.00")
        self.assertContains(response, "Your share 400.00", count=1)
        self.assertContains(response, "Your share", count=1)

    def test_dashboard_counts_only_users_part_of_incomes(self):
        loan = self.create_loan(self.user, "1000.00", ("Mom", "600.00"))
        Debt.objects.create(
            income=loan,
            person=Person.objects.create(user=self.user, name="Dad"),
            direction=Debt.Direction.OWED_BY_ME,
            amount=Decimal("100.00"),
        ).pay_off()
        Income.objects.create(
            user=self.user, amount=Decimal("1500.00"), category=self.salary
        )
        Income.objects.create(
            user=self.other_user, amount=Decimal("999.00"), category=self.salary
        )

        self.client.login(username="alice", password="secret123")
        response = self.client.get(reverse("money_app:dashboard"))

        self.assertEqual(response.context["ytd_income"], Decimal("1800.00"))


class SignUpViewTests(TestCase):
    def test_user_can_sign_up(self):
        response = self.client.post(
            reverse("money_app:signup"),
            data={
                "username": "charlie",
                "password1": "super-secret-pass123",
                "password2": "super-secret-pass123",
            },
        )

        self.assertRedirects(response, reverse("money_app:expenses"))
        self.assertTrue(User.objects.filter(username="charlie").exists())
