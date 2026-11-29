from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render

from ..forms import RepaymentForm
from ..models import Category, Debt, Person
from ._utils import paginate, parse_day, parse_decimal, parse_month_year, parse_year

DIRECTION_FILTER_OPTIONS = [
    (Debt.Direction.OWED_TO_ME, "Owed to you"),
    (Debt.Direction.OWED_BY_ME, "You owe"),
]


@login_required
def debts(request):
    user_debts = (
        Debt.objects.for_user(request.user)
        .with_repaid()
        .select_related("person", "expense__category", "income__category")
    )
    open_debts = user_debts.filter(settled_on__isnull=True)
    # What is still owed: the amounts minus what has been paid back.
    owed_to_me = Sum(
        "remaining",
        filter=Q(direction=Debt.Direction.OWED_TO_ME),
        default=Decimal("0"),
    )
    owed_by_me = Sum(
        "remaining",
        filter=Q(direction=Debt.Direction.OWED_BY_ME),
        default=Decimal("0"),
    )

    balances = []
    for row in (
        open_debts.values("person__name")
        .annotate(owed_to_me=owed_to_me, owed_by_me=owed_by_me)
        .order_by("person__name")
    ):
        net = row["owed_to_me"] - row["owed_by_me"]
        balances.append({**row, "net": abs(net), "they_owe_me": net > 0})

    # The filters narrow the two lists; the totals and balances above them stay
    # the overall picture.
    people = list(Person.objects.filter(user=request.user))
    categories = list(
        Category.objects.filter(
            type__in=[Category.Type.EXPENSE, Category.Type.INCOME]
        ).order_by("type", "name")
    )
    # The lists filter and sort by the date of the debt's expense or income.
    listed_debts = user_debts.annotate(
        transaction_date=Coalesce("expense__date", "income__date")
    )
    filters, listed_debts = filter_debts(listed_debts, request.GET, people, categories)
    open_listed = listed_debts.filter(settled_on__isnull=True).order_by(
        "person__name", "-transaction_date", "-id"
    )
    settled = listed_debts.filter(settled_on__isnull=False).order_by(
        "-settled_on", "-id"
    )

    context = {
        "totals": open_debts.aggregate(owed_to_me=owed_to_me, owed_by_me=owed_by_me),
        "balances": balances,
        "has_debts": user_debts.exists(),
        "filters": filters,
        "has_active_filters": any(filters.values()),
        "people": people,
        "categories": categories,
        "direction_options": DIRECTION_FILTER_OPTIONS,
        # Each list pages on its own, so it has its own page parameter.
        "open_debts": paginate(request, open_listed, page_param="open_page"),
        "settled_debts": paginate(request, settled, page_param="settled_page"),
    }
    return render(request, "money_app/debts.html", context)


def filter_debts(debts, params, people, categories):
    """Apply the filters in the query string to the debts.

    The debts must be annotated with `transaction_date`. Returns the filters
    that were applied, for the page to show, and the filtered debts. Invalid
    values are ignored rather than failing the page.
    """
    filters = {
        "date": "",
        "month_year": "",
        "year": "",
        "people": [],
        "direction": "",
        "amount_min": "",
        "amount_max": "",
        "category": "",
    }

    day = parse_day(params.get("date", "").strip())
    if day is not None:
        debts = debts.filter(transaction_date=day)
        filters["date"] = day.isoformat()

    year, month = parse_month_year(params.get("month_year", "").strip())
    if year is not None:
        debts = debts.filter(transaction_date__year=year, transaction_date__month=month)
        filters["month_year"] = f"{year:04d}-{month:02d}"

    year = parse_year(params.get("year", "").strip())
    if year is not None:
        debts = debts.filter(transaction_date__year=year)
        filters["year"] = str(year)

    person_ids = {str(person.id) for person in people}
    selected_people = [
        person_id
        for person_id in dict.fromkeys(params.getlist("person"))
        if person_id in person_ids
    ]
    if selected_people:
        debts = debts.filter(person_id__in=selected_people)
        filters["people"] = selected_people

    direction = params.get("direction", "")
    if direction in Debt.Direction.values:
        debts = debts.filter(direction=direction)
        filters["direction"] = direction

    for name, lookup in (("amount_min", "amount__gte"), ("amount_max", "amount__lte")):
        raw_amount = params.get(name, "").strip()
        amount = parse_decimal(raw_amount)
        if amount is not None:
            debts = debts.filter(**{lookup: amount})
            filters[name] = raw_amount

    category = params.get("category", "")
    if category in {str(option.id) for option in categories}:
        debts = debts.filter(
            Q(expense__category_id=category) | Q(income__category_id=category)
        )
        filters["category"] = category

    return filters, debts


@login_required
def debt_detail(request, debt_id):
    debt = get_object_or_404(
        Debt.objects.for_user(request.user)
        .with_repaid()
        .select_related("person", "expense__category", "income__category"),
        pk=debt_id,
    )
    form = RepaymentForm(debt=debt)

    if request.method == "POST":
        form = RepaymentForm(request.POST, debt=debt)
        if form.is_valid():
            form.save()
            return redirect("money_app:debt_detail", debt_id=debt.id)

    return render(
        request,
        "money_app/debt_detail.html",
        {
            "debt": debt,
            "repayments": paginate(request, debt.repayments.all()),
            "form": form,
        },
    )


@login_required
def delete_repayment(request, debt_id, repayment_id):
    # Like the delete views, a GET only redirects and never changes data.
    if request.method == "POST":
        debt = get_object_or_404(Debt.objects.for_user(request.user), pk=debt_id)
        get_object_or_404(debt.repayments, pk=repayment_id).delete()
    return redirect("money_app:debt_detail", debt_id=debt_id)


@login_required
def settle_debt(request, debt_id):
    return _change_debt(request, debt_id, Debt.pay_off)


@login_required
def reopen_debt(request, debt_id):
    return _change_debt(request, debt_id, Debt.reopen)


def _change_debt(request, debt_id, change):
    # Like the delete views, a GET only redirects and never changes data.
    if request.method == "POST":
        change(get_object_or_404(Debt.objects.for_user(request.user), pk=debt_id))
    return redirect("money_app:debts")
