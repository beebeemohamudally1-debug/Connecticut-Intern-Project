"""The subscription plans a handyman can choose. An administrator adds and edits them on the Manage plans page.

How a plan is used
  * Other code names a plan by its `code` ("monthly"), which never changes. The name, price and length can.
  * Each subscription invoice keeps its own copy of the plan's name, price and length (Invoice.plan_name,
    total_amount, plan_months). So an edit only counts from the next invoice: nothing already issued or paid changes.
  * A plan is never deleted. Switched off, it is hidden from new subscribers; handymen who pay for it keep it.
  * At least one plan is always on, so a new handyman can always subscribe.
"""
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils.text import slugify

MONTHLY, YEARLY = 'monthly', 'yearly'          # the two first plans (created by migration 0022)
MAX_MONTHS = 24


class SubscriptionPlan(models.Model):
    code = models.SlugField(max_length=30, unique=True, editable=False)
    name = models.CharField(max_length=40)
    price = models.DecimalField('Price (MUR)', max_digits=10, decimal_places=2,
                                validators=[MinValueValidator(Decimal('0.01'), 'The price must be more than 0.')])
    months = models.PositiveSmallIntegerField(
        'Length (months)', validators=[MinValueValidator(1, 'A plan lasts at least 1 month.'),
                                       MaxValueValidator(MAX_MONTHS, f'A plan lasts at most {MAX_MONTHS} months.')])
    description = models.CharField(max_length=160, blank=True)
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')

    class Meta:
        ordering = ['sort_order', 'months', 'pk']
        constraints = [
            models.UniqueConstraint(Lower('name'), name='one_plan_per_name',
                                    violation_error_message='Another plan already has this name.'),
            models.CheckConstraint(condition=Q(price__gt=0), name='plan_price_above_zero',
                                   violation_error_message='The price must be more than 0.'),
            models.CheckConstraint(condition=Q(months__gte=1, months__lte=MAX_MONTHS), name='plan_length_in_range',
                                   violation_error_message=f'A plan lasts between 1 and {MAX_MONTHS} months.'),
        ]

    def __str__(self):
        return self.name

    @property
    def per_month(self):
        return (self.price / self.months).quantize(Decimal('0.01'))

    @property
    def length(self):
        """1 -> "1 month", 12 -> "1 year", 18 -> "18 months"."""
        if self.months % 12 == 0:
            years = self.months // 12
            return f"{years} year{'s' if years > 1 else ''}"
        return f"{self.months} month{'s' if self.months > 1 else ''}"

    # ---- changes by an administrator
    @staticmethod
    def _check_actor(by):
        if getattr(by, 'role', None) != 'admin':
            raise ValidationError('Only an administrator can change the plans.')

    def save_by(self, by):
        """Save a new or an edited plan. A new plan gets its code here, from its first name."""
        self._check_actor(by)
        self.name = ' '.join((self.name or '').split())
        self.updated_by = by
        if not self.code:
            self.code = _free_code(self.name)
            if not self.sort_order:
                last = SubscriptionPlan.objects.order_by('-sort_order').values_list('sort_order', flat=True).first()
                self.sort_order = (last or 0) + 1
        self.full_clean()
        self.save()
        return self

    @classmethod
    def switch(cls, pk, on, by):
        """Offer a plan again, or stop offering it. Returns the plan, with `changed` False when nothing was to do."""
        cls._check_actor(by)
        with transaction.atomic():
            plans = {plan.pk: plan for plan in cls.objects.select_for_update()}
            plan = plans[pk]
            plan.changed = plan.is_active != on
            if not plan.changed:
                return plan
            if not on and not any(other.is_active for other in plans.values() if other.pk != pk):
                raise ValidationError(f'{plan.name} is the only plan on offer. Switch another plan on first.')
            plan.is_active, plan.updated_by = on, by
            plan.save(update_fields=['is_active', 'updated_by', 'updated_at'])
        return plan


def _free_code(name):
    base = slugify(name)[:24] or 'plan'
    code, number = base, 2
    while SubscriptionPlan.objects.filter(code=code).exists():
        code, number = f'{base}-{number}', number + 1
    return code


# ------------------------------------------------------------------ reading the plans
def get_plan(code):
    plan = SubscriptionPlan.objects.filter(code=code or '').first()
    if plan is None:
        raise ValidationError('Choose one of the plans in the list.')
    return plan


def plans_by_code():
    """Every plan, also the ones that are switched off. For pages that show many subscriptions at once."""
    return {plan.code: plan for plan in SubscriptionPlan.objects.all()}


def plan_choices():
    """(code, name) of every plan, for filters. A plan that is switched off can still have subscribers."""
    return [(plan.code, plan.name if plan.is_active else f'{plan.name} (off)') for plan in SubscriptionPlan.objects.all()]


def default_plan():
    """The plan of a handyman who has not chosen yet: the first one on offer."""
    plan = SubscriptionPlan.objects.filter(is_active=True).first()
    if plan is None:
        raise ValidationError('No plan is on offer. Ask the administrator to switch one on.')
    return plan


def plan_price(code):
    """Today's fee in MUR for a plan."""
    return get_plan(code).price


def saving_percent(saving, full):
    """The saving as a whole percentage, rounded to the nearest: MUR 100 off MUR 1,500 is 7% (6.67), not 6%.
    static/payments/js/admin_plans.js rounds the same way."""
    if not saving or not full:
        return 0
    return int((saving * 100 / full).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def plan_options(keep=''):
    """The plans as the "choose a plan" cards need them. keep: the code of a plan to show although it is switched off."""
    plans = [plan for plan in SubscriptionPlan.objects.all() if plan.is_active or plan.code == keep]
    offered = [plan for plan in plans if plan.is_active]
    shortest = min(offered, key=lambda plan: (plan.months, plan.price), default=None)
    options = []
    for plan in plans:
        full = shortest.price / shortest.months * plan.months if shortest else plan.price
        saving = max((full - plan.price).quantize(Decimal('0.01')), Decimal('0'))
        options.append({'code': plan.code, 'label': plan.name, 'price': plan.price, 'months': plan.months,
                        'length': plan.length, 'per_month': plan.per_month, 'description': plan.description,
                        'is_active': plan.is_active, 'saving': saving,
                        'saving_percent': saving_percent(saving, full)})
    best = max(options, key=lambda option: option['saving'], default=None)
    for option in options:
        option['best'] = bool(option is best and option['saving'] and option['is_active'])
    return options
