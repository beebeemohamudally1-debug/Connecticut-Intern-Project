"""The handyman's bank details, so the administrator knows where to send the payout (spec 14.8).

Kept here, on the payout side, so the handyman profile (owned by the Handyman team) is not changed.
Until a handyman adds them, the payout pages say "not provided"."""
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

User = settings.AUTH_USER_MODEL


class HandymanBankDetails(models.Model):
    handyman = models.OneToOneField(User, on_delete=models.CASCADE, related_name='bank_details')
    bank_name = models.CharField(max_length=80)
    account_holder = models.CharField(max_length=120)
    account_number = models.CharField(max_length=40)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = 'handyman bank details'

    def __str__(self):
        return f'{self.handyman}: {self.bank_name} {self.masked_number}'

    def clean(self):
        number = (self.account_number or '').replace(' ', '')
        if not number.isalnum() or len(number) < 6:
            raise ValidationError({'account_number': 'Enter the account number (letters and digits, at least 6).'})

    @property
    def masked_number(self):
        number = (self.account_number or '').replace(' ', '')
        return ('*' * max(len(number) - 4, 0)) + number[-4:]


def bank_details_of(user):
    """The handyman's bank details, or None until they add them."""
    return HandymanBankDetails.objects.filter(handyman=user).first()
