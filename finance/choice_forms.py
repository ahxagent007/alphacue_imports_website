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
        initial=ChoiceTranche.SOURCE_AT_DARAZ, label='Where the goods are',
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


class ProductChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return f'{obj.display_name} (SKU {obj.sku_id})'


class ChoiceProductCreateForm(forms.Form):
    sku_id = forms.CharField(
        max_length=40, label='Daraz SKU ID', widget=forms.TextInput(attrs=TEXT_INPUT),
        help_text='The number Daraz uses — Supply Chain → Manage Fulfillment SKU, '
                  'or the "SKU ID" column in a statement. Statements find the product by it.',
    )
    seller_sku = forms.CharField(max_length=120, required=False, label='Seller SKU',
                                 widget=forms.TextInput(attrs=TEXT_INPUT))
    name = forms.CharField(max_length=200, required=False, widget=forms.TextInput(attrs=TEXT_INPUT),
                           help_text='How it should read on these screens.')
    item_id = forms.CharField(max_length=40, required=False, label='Daraz Item / Product ID',
                              widget=forms.TextInput(attrs=TEXT_INPUT))
    variant = forms.ModelChoiceField(
        queryset=None, required=False, widget=forms.Select(attrs=SELECT),
        label='Product in our stock',
        help_text='Needed only to send units from your own stock.',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from store.models import ProductVariant
        self.fields['variant'].queryset = ProductVariant.objects.select_related('product').order_by('product__name')

    def clean_sku_id(self):
        sku_id = self.cleaned_data['sku_id'].strip()
        if ChoiceProduct.objects.filter(sku_id=sku_id).exists():
            raise forms.ValidationError('A product with this SKU ID already exists.')
        return sku_id


class ShipmentForm(forms.Form):
    date = forms.DateField(widget=forms.DateInput(attrs=DATE_INPUT), initial=timezone.now().date,
                           label='Date sent')
    reference = forms.CharField(
        max_length=60, required=False, label='Daraz inbound order no.',
        widget=forms.TextInput(attrs=TEXT_INPUT),
        help_text='From Supply Chain → Manage Inbound Order. Optional.',
    )
    notes = forms.CharField(max_length=255, required=False, widget=forms.TextInput(attrs=TEXT_INPUT))


class ShipmentLineForm(TrancheForm):
    """One product line of a shipment: which product, how many, whose money."""

    product = ProductChoiceField(queryset=ChoiceProduct.objects.none(), widget=forms.Select(attrs=SELECT))

    def __init__(self, *args, default_investor=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Set as the field's default, not as row data, so an untouched row still
        # counts as empty and is skipped.
        if default_investor is not None:
            self.fields['investor'].initial = default_investor.pk
        # Dates and notes come from the shipment, not the line.
        del self.fields['start_date']
        del self.fields['notes']
        self.fields['product'].queryset = ChoiceProduct.objects.filter(is_active=True).order_by('seller_sku', 'sku_id')
        self.fields['quantity'].widget.attrs['placeholder'] = 'pcs'
        self.fields['unit_cost'].help_text = ''
        self.fields['unit_cost'].widget.attrs['placeholder'] = '৳'
        self.fields['profit_share_percent'].widget.attrs['placeholder'] = '%'


class BaseShipmentLineFormSet(forms.BaseFormSet):
    def clean(self):
        if any(self.errors):
            return
        if not any(form.cleaned_data for form in self.forms
                   if form.has_changed() and not form.cleaned_data.get('DELETE')):
            raise forms.ValidationError('Add at least one product line.')

    @property
    def lines(self):
        return [form.cleaned_data for form in self.forms
                if form.has_changed() and form.cleaned_data]


ShipmentLineFormSet = forms.formset_factory(
    ShipmentLineForm, formset=BaseShipmentLineFormSet, extra=4, max_num=60,
)
