"""
finance/choice_forms.py
───────────────────────
M11 — Daraz Choice data entry. Like every finance form, these validate only;
finance.choice does the posting.
"""

from decimal import Decimal

from django import forms
from django.utils import timezone

from .forms import DATE_INPUT, NUMBER_INPUT, SELECT, TEXT_INPUT, _money_accounts
from .models import ChoiceProduct, ChoiceTranche, Investor

ZERO = Decimal('0.00')


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault('widget', MultipleFileInput(attrs={'class': 'form-input', 'accept': '.xlsx'}))
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single = super().clean
        if isinstance(data, (list, tuple)):
            return [single(item, initial) for item in data]
        return [single(data, initial)]


class StatementImportForm(forms.Form):
    files = MultipleFileField(
        label='Statement files',
        help_text='One or more .xlsx files from Finance → My Statement → Download. '
                  'They are applied oldest first.',
    )
    allow_untracked = forms.BooleanField(
        required=False, label='Import anyway if a product runs out of tranches',
        help_text='Extra units are booked as AlphaCue\'s at zero cost and flagged.',
    )

    def clean_files(self):
        files = self.cleaned_data['files']
        for f in files:
            if not f.name.lower().endswith('.xlsx'):
                raise forms.ValidationError(f'{f.name} is not an .xlsx file.')
            if f.size > 10 * 1024 * 1024:
                raise forms.ValidationError(f'{f.name} is larger than 10 MB.')
        return files


class ChoiceProductForm(forms.ModelForm):
    class Meta:
        model = ChoiceProduct
        fields = ['name', 'variant', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs=TEXT_INPUT),
            'variant': forms.Select(attrs=SELECT),
        }
        labels = {'variant': 'Product in our stock'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['variant'].queryset = (
            self.fields['variant'].queryset.select_related('product').order_by('product__name'))
        self.fields['variant'].required = False


class TrancheForm(forms.Form):
    investor = forms.ModelChoiceField(
        queryset=Investor.objects.none(), required=False,
        widget=forms.Select(attrs=SELECT), empty_label='AlphaCue (our own units)',
    )
    quantity = forms.IntegerField(min_value=1, widget=forms.NumberInput(attrs={**NUMBER_INPUT, 'step': '1', 'min': '1'}))
    goods_source = forms.ChoiceField(
        choices=ChoiceTranche.SOURCE_CHOICES, widget=forms.Select(attrs=SELECT),
        label='Where the goods are',
    )
    unit_cost = forms.DecimalField(
        max_digits=12, decimal_places=2, required=False,
        widget=forms.NumberInput(attrs=NUMBER_INPUT), label='Cost per unit (৳)',
        help_text='For goods already at Daraz. Units sent from our stock take their real FIFO cost.',
    )
    profit_share_percent = forms.DecimalField(
        max_digits=6, decimal_places=3, required=False, initial=Decimal('50'),
        widget=forms.NumberInput(attrs={**NUMBER_INPUT, 'max': '100'}),
        label="Investor's profit share (%)",
    )
    start_date = forms.DateField(widget=forms.DateInput(attrs=DATE_INPUT), initial=timezone.now().date)
    notes = forms.CharField(max_length=255, required=False, widget=forms.TextInput(attrs=TEXT_INPUT))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['investor'].queryset = Investor.objects.filter(is_active=True).order_by('name')

    def clean(self):
        data = super().clean()
        if data.get('goods_source') == ChoiceTranche.SOURCE_AT_DARAZ and data.get('unit_cost') is None:
            self.add_error('unit_cost', 'Enter what each unit cost.')
        percent = data.get('profit_share_percent')
        if data.get('investor') and percent is None:
            self.add_error('profit_share_percent', "Enter the investor's share of the profit.")
        if percent is not None and not (ZERO <= percent <= Decimal('100')):
            self.add_error('profit_share_percent', 'Between 0 and 100.')
        return data


class DamageForm(forms.Form):
    quantity = forms.IntegerField(min_value=1, widget=forms.NumberInput(attrs={**NUMBER_INPUT, 'step': '1', 'min': '1'}))
    tranche = forms.ModelChoiceField(
        queryset=ChoiceTranche.objects.none(), required=False,
        widget=forms.Select(attrs=SELECT), empty_label='Oldest units first (FIFO)',
        help_text='Whoever owns the tranche carries the loss.',
    )
    date = forms.DateField(widget=forms.DateInput(attrs=DATE_INPUT), initial=timezone.now().date)
    note = forms.CharField(max_length=255, required=False, widget=forms.TextInput(attrs=TEXT_INPUT))

    def __init__(self, *args, product=None, **kwargs):
        super().__init__(*args, **kwargs)
        if product is not None:
            self.fields['tranche'].queryset = product.tranches.select_related('investor')


class ReceiveForm(forms.Form):
    account = forms.ModelChoiceField(
        queryset=_money_accounts(), widget=forms.Select(attrs=SELECT), label='Received into',
    )
    date = forms.DateField(widget=forms.DateInput(attrs=DATE_INPUT), initial=timezone.now().date)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = _money_accounts()


class InvestorMoneyForm(forms.Form):
    KIND_PAYOUT = 'payout'
    KIND_FUNDING = 'funding'

    kind = forms.ChoiceField(
        choices=[(KIND_PAYOUT, 'Payout — we pay the investor their earnings'),
                 (KIND_FUNDING, 'Funding — the investor sends cash for new units')],
        widget=forms.Select(attrs=SELECT),
    )
    amount = forms.DecimalField(max_digits=14, decimal_places=2, widget=forms.NumberInput(attrs=NUMBER_INPUT))
    account = forms.ModelChoiceField(queryset=_money_accounts(), widget=forms.Select(attrs=SELECT),
                                     label='Money account')
    date = forms.DateField(widget=forms.DateInput(attrs=DATE_INPUT), initial=timezone.now().date)
    reference = forms.CharField(max_length=100, required=False, widget=forms.TextInput(attrs=TEXT_INPUT),
                                help_text='bKash TrxID, cheque number…')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['account'].queryset = _money_accounts()

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if amount <= ZERO:
            raise forms.ValidationError('Enter a positive amount.')
        return amount
