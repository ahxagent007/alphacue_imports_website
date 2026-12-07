"""
finance/choice_views.py
───────────────────────
M11 — Daraz Choice screens: overview, statement import, products and their
tranches, damage, and each investor's Daraz Choice account.
"""

from django.contrib import messages
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from .choice import (
    create_product, send_shipment, undo_shipment, why_shipment_cannot_be_undone,
    add_tranche, import_statements, investor_summaries, investor_summary,
    overview, product_rows, receive_settlement, record_damage,
    record_investor_funding, record_investor_payout, remove_tranche,
    settlement_breakdown, undo_damage, undo_investor_movement,
    undo_settlement, unreceive_settlement, why_settlement_cannot_be_undone,
    why_tranche_cannot_be_removed,
)
from .choice_forms import (
    ChoiceProductCreateForm, ShipmentForm, ShipmentLineFormSet,
    ChoiceProductForm, DamageForm, InvestorMoneyForm, ReceiveForm,
    StatementImportForm, TrancheForm,
)
from .decorators import finance_staff_required
from .exceptions import LedgerError
from .models import (
    ChoiceDamage, ChoiceInvestorMovement, ChoiceOrderLine, ChoiceProduct,
    ChoiceSettlement, ChoiceShipment, ChoiceTranche, Investor,
)


def _reason(request):
    return (request.POST.get('reason') or '').strip()


@finance_staff_required
def choice_dashboard(request):
    """GET /manage/finance/choice/"""
    investors = Investor.objects.filter(choice_tranches__isnull=False).distinct().order_by('name')
    return render(request, 'finance/choice/dashboard.html', {
        'summary': overview(),
        'products': product_rows(),
        'settlements': ChoiceSettlement.objects.select_related('received_into')[:12],
        'shipments': ChoiceShipment.objects.annotate(
            lines=Count('tranches'), pieces=Sum('tranches__quantity'))[:8],
        'investors': investor_summaries(investors),
    })


@finance_staff_required
def choice_import(request):
    """GET/POST /manage/finance/choice/import/"""
    form = StatementImportForm(request.POST or None, request.FILES or None)
    results = new_products = None

    if request.method == 'POST' and form.is_valid():
        files = [(f, f.name) for f in form.cleaned_data['files']]
        try:
            results, new_products = import_statements(
                files, allow_untracked=form.cleaned_data['allow_untracked'],
                created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
            # Products are created even when the import is refused, so their
            # tranches can be added before trying again.
            fresh = ChoiceProduct.objects.filter(tranches__isnull=True, order_lines__isnull=True)
            if fresh.exists():
                messages.warning(
                    request,
                    f'{fresh.count()} product(s) have no tranches yet — add who funded '
                    f'their units, then import again.')
        else:
            imported = [r for r in results if r.outcome == 'imported']
            if imported:
                messages.success(request, f'{len(imported)} statement(s) imported.')
            form = StatementImportForm()

    return render(request, 'finance/choice/import.html', {
        'form': form, 'results': results, 'new_products': new_products,
    })


# ── Statements ────────────────────────────────────────────────────────────────

@finance_staff_required
def choice_settlement_detail(request, pk):
    """GET /manage/finance/choice/statements/<pk>/"""
    settlement = get_object_or_404(
        ChoiceSettlement.objects.select_related('transaction', 'received_into', 'receipt_transaction'),
        pk=pk)
    lines = settlement.lines.select_related('product', 'tranche__investor').order_by('kind', 'product__seller_sku', 'id')
    return render(request, 'finance/choice/settlement_detail.html', {
        'settlement': settlement,
        'breakdown': settlement_breakdown(settlement),
        'lines': lines,
        'receive_form': ReceiveForm(),
        'cannot_undo': why_settlement_cannot_be_undone(settlement),
        'undo_url': reverse('finance:choice_settlement_undo', kwargs={'pk': settlement.pk}),
    })


@finance_staff_required
def choice_settlement_receive(request, pk):
    """POST /manage/finance/choice/statements/<pk>/receive/"""
    settlement = get_object_or_404(ChoiceSettlement, pk=pk)
    if request.method == 'POST':
        form = ReceiveForm(request.POST)
        if form.is_valid():
            try:
                receive_settlement(settlement, account=form.cleaned_data['account'],
                                   date=form.cleaned_data['date'], created_by=request.user)
            except LedgerError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(
                    request,
                    f'৳{settlement.net_payout:,.2f} from {settlement.statement_no} received. '
                    f'Investor shares from it are now payable.')
        else:
            messages.error(request, 'Choose the account and date the money arrived.')
    return redirect('finance:choice_settlement_detail', pk=pk)


@finance_staff_required
def choice_settlement_unreceive(request, pk):
    """POST /manage/finance/choice/statements/<pk>/unreceive/"""
    settlement = get_object_or_404(ChoiceSettlement, pk=pk)
    if request.method == 'POST':
        try:
            unreceive_settlement(settlement, reason=_reason(request), created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Payout taken back. The entry and its reversal stay in the history.')
    return redirect('finance:choice_settlement_detail', pk=pk)


@finance_staff_required
def choice_settlement_undo(request, pk):
    """POST /manage/finance/choice/statements/<pk>/undo/"""
    settlement = get_object_or_404(ChoiceSettlement, pk=pk)
    if request.method != 'POST':
        return redirect('finance:choice_settlement_detail', pk=pk)
    number = settlement.statement_no
    try:
        undo_settlement(settlement, reason=_reason(request), created_by=request.user)
    except LedgerError as exc:
        messages.error(request, str(exc))
        return redirect('finance:choice_settlement_detail', pk=pk)
    messages.success(request, f'{number} undone. Its units are back in their tranches; it can be imported again.')
    return redirect('finance:choice_dashboard')


# ── Products and tranches ─────────────────────────────────────────────────────

@finance_staff_required
def choice_product_detail(request, pk):
    """GET /manage/finance/choice/products/<pk>/"""
    product = get_object_or_404(ChoiceProduct.objects.select_related('variant__product'), pk=pk)
    tranches = list(product.tranches.select_related('investor', 'transaction', 'shipment'))
    for t in tranches:
        t.cannot_remove = why_tranche_cannot_be_removed(t)
    recent = (product.order_lines.select_related('settlement', 'tranche__investor')
              .order_by('-settlement__period_start', '-id')[:50])
    damages = ChoiceDamage.objects.filter(tranche__product=product).select_related('tranche__investor')
    return render(request, 'finance/choice/product_detail.html', {
        'product': product,
        'tranches': tranches,
        'remaining': sum(t.qty_remaining for t in tranches),
        'recent': recent,
        'damages': damages,
    })


@finance_staff_required
def choice_product_edit(request, pk):
    """GET/POST /manage/finance/choice/products/<pk>/edit/"""
    product = get_object_or_404(ChoiceProduct, pk=pk)
    form = ChoiceProductForm(request.POST or None, instance=product)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, f'{product.display_name} updated.')
        return redirect('finance:choice_product_detail', pk=pk)
    return render(request, 'finance/choice/product_form.html', {'form': form, 'product': product})


@finance_staff_required
def choice_tranche_create(request, pk):
    """GET/POST /manage/finance/choice/products/<pk>/tranches/new/"""
    product = get_object_or_404(ChoiceProduct, pk=pk)
    form = TrancheForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            tranche = add_tranche(
                product=product, investor=data['investor'], quantity=data['quantity'],
                unit_cost=data['unit_cost'], profit_share_percent=data['profit_share_percent'] or 0,
                goods_source=data['goods_source'], start_date=data['start_date'],
                notes=data['notes'], created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'Tranche #{tranche.sequence} added: {tranche.quantity} pcs for {tranche.owner_name}.')
            return redirect('finance:choice_product_detail', pk=pk)
    return render(request, 'finance/choice/tranche_form.html', {
        'form': form, 'product': product,
        'existing': product.tranches.select_related('investor'),
    })


@finance_staff_required
def choice_tranche_remove(request, pk):
    """POST /manage/finance/choice/tranches/<pk>/remove/"""
    tranche = get_object_or_404(ChoiceTranche, pk=pk)
    product_pk = tranche.product_id
    if request.method == 'POST':
        try:
            remove_tranche(tranche, reason=_reason(request), created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Tranche removed. Its stock entry has been reversed.')
    return redirect('finance:choice_product_detail', pk=product_pk)


@finance_staff_required
def choice_damage_create(request, pk):
    """GET/POST /manage/finance/choice/products/<pk>/damage/"""
    product = get_object_or_404(ChoiceProduct, pk=pk)
    form = DamageForm(request.POST or None, product=product)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            record_damage(product=product, quantity=data['quantity'], date=data['date'],
                          note=data['note'], tranche=data['tranche'], created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'{data["quantity"]} damaged unit(s) recorded.')
            return redirect('finance:choice_product_detail', pk=pk)
    return render(request, 'finance/choice/damage_form.html', {'form': form, 'product': product})


@finance_staff_required
def choice_damage_undo(request, pk):
    """POST /manage/finance/choice/damage/<pk>/undo/"""
    damage = get_object_or_404(ChoiceDamage.objects.select_related('tranche'), pk=pk)
    product_pk = damage.tranche.product_id
    if request.method == 'POST':
        try:
            undo_damage(damage, reason=_reason(request), created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Damage taken back. The units are counted as at Daraz again.')
    return redirect('finance:choice_product_detail', pk=product_pk)


# ── Investors ─────────────────────────────────────────────────────────────────

@finance_staff_required
def choice_investor_detail(request, pk):
    """GET /manage/finance/choice/investors/<pk>/ — printable for the investor."""
    investor = get_object_or_404(Investor, pk=pk)
    summary = investor_summary(investor)
    tranches = investor.choice_tranches.select_related('product').order_by('product__seller_sku', 'sequence')
    per_statement = (
        ChoiceOrderLine.objects.filter(tranche__investor=investor)
        .values('settlement', 'settlement__statement_no', 'settlement__period_start',
                'settlement__period_end', 'settlement__received_date')
        .order_by('-settlement__period_start'))
    per_statement = per_statement.annotate(
        units=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_SALE))
        - Count('id', filter=Q(kind=ChoiceOrderLine.KIND_RETURN)),
        net=Sum('net'), cost=Sum('unit_cost'), profit=Sum('investor_profit'),
        amount=Sum('investor_amount'))
    return render(request, 'finance/choice/investor_detail.html', {
        'investor': investor,
        's': summary,
        'tranches': tranches,
        'per_statement': per_statement,
        'movements': investor.choice_movements.select_related('account', 'transaction'),
        'damages': ChoiceDamage.objects.filter(tranche__investor=investor).select_related('tranche__product'),
        'form': InvestorMoneyForm(initial={'amount': summary['due'] if summary['due'] > 0 else None}),
    })


@finance_staff_required
def choice_investor_money(request, pk):
    """POST /manage/finance/choice/investors/<pk>/money/"""
    investor = get_object_or_404(Investor, pk=pk)
    if request.method == 'POST':
        form = InvestorMoneyForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            action = (record_investor_payout if data['kind'] == InvestorMoneyForm.KIND_PAYOUT
                      else record_investor_funding)
            try:
                action(investor=investor, amount=data['amount'], account=data['account'],
                       date=data['date'], reference=data['reference'], created_by=request.user)
            except LedgerError as exc:
                messages.error(request, str(exc))
            else:
                word = 'paid to' if data['kind'] == InvestorMoneyForm.KIND_PAYOUT else 'received from'
                messages.success(request, f'৳{data["amount"]:,.2f} {word} {investor.name}.')
        else:
            messages.error(request, 'Check the amount, account and date.')
    return redirect('finance:choice_investor_detail', pk=pk)


@finance_staff_required
def choice_investor_money_undo(request, pk):
    """POST /manage/finance/choice/investor-money/<pk>/undo/"""
    movement = get_object_or_404(ChoiceInvestorMovement, pk=pk)
    if request.method == 'POST':
        try:
            undo_investor_movement(movement, reason=_reason(request), created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, 'Undone. The opposite entry has been posted and both stay in the history.')
    return redirect('finance:choice_investor_detail', pk=movement.investor_id)


# ── Sending goods to Daraz ────────────────────────────────────────────────────

@finance_staff_required
def choice_product_create(request):
    """GET/POST /manage/finance/choice/products/new/"""
    form = ChoiceProductCreateForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            product = create_product(**data)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, f'{product.display_name} added. Record its units with "Send to Daraz".')
            next_url = request.GET.get('next', '')
            if next_url == 'shipment':
                return redirect('finance:choice_shipment_create')
            return redirect('finance:choice_product_detail', pk=product.pk)
    return render(request, 'finance/choice/product_create.html', {'form': form})


@finance_staff_required
def choice_shipment_create(request):
    """GET/POST /manage/finance/choice/shipments/new/[?investor=<pk>]"""
    investor = None
    investor_pk = request.GET.get('investor', '')
    if investor_pk.isdigit():
        investor = Investor.objects.filter(pk=investor_pk).first()

    form = ShipmentForm(request.POST or None)
    formset = ShipmentLineFormSet(request.POST or None, prefix='lines',
                                  form_kwargs={'default_investor': investor})

    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        data = form.cleaned_data
        try:
            shipment = send_shipment(lines=formset.lines, date=data['date'],
                                     reference=data['reference'], notes=data['notes'],
                                     created_by=request.user)
        except LedgerError as exc:
            messages.error(request, str(exc))
        else:
            pieces = sum(t.quantity for t in shipment.tranches.all())
            messages.success(request, f'{shipment.label} recorded: {pieces} pcs across '
                                      f'{shipment.tranches.count()} line(s).')
            return redirect('finance:choice_shipment_detail', pk=shipment.pk)

    return render(request, 'finance/choice/shipment_form.html', {
        'form': form, 'formset': formset, 'investor': investor,
        'has_products': ChoiceProduct.objects.filter(is_active=True).exists(),
    })


@finance_staff_required
def choice_shipment_list(request):
    """GET /manage/finance/choice/shipments/"""
    shipments = ChoiceShipment.objects.annotate(
        lines=Count('tranches'), pieces=Sum('tranches__quantity'),
        sold=Sum('tranches__qty_sold'))
    return render(request, 'finance/choice/shipment_list.html', {'shipments': shipments})


@finance_staff_required
def choice_shipment_detail(request, pk):
    """GET /manage/finance/choice/shipments/<pk>/"""
    shipment = get_object_or_404(ChoiceShipment, pk=pk)
    tranches = shipment.tranches.select_related('product', 'investor').order_by('product__seller_sku', 'sequence')
    by_owner = {}
    for t in tranches:
        row = by_owner.setdefault(t.owner_name, {'pieces': 0, 'value': 0})
        row['pieces'] += t.quantity
        row['value'] += t.quantity * t.unit_cost
    return render(request, 'finance/choice/shipment_detail.html', {
        'shipment': shipment,
        'tranches': tranches,
        'by_owner': by_owner,
        'cannot_undo': why_shipment_cannot_be_undone(shipment),
        'undo_url': reverse('finance:choice_shipment_undo', kwargs={'pk': shipment.pk}),
    })


@finance_staff_required
def choice_shipment_undo(request, pk):
    """POST /manage/finance/choice/shipments/<pk>/undo/"""
    shipment = get_object_or_404(ChoiceShipment, pk=pk)
    if request.method != 'POST':
        return redirect('finance:choice_shipment_detail', pk=pk)
    label = shipment.label
    try:
        undo_shipment(shipment, reason=_reason(request), created_by=request.user)
    except LedgerError as exc:
        messages.error(request, str(exc))
        return redirect('finance:choice_shipment_detail', pk=pk)
    messages.success(request, f'{label} undone. Its tranches are gone and their entries reversed.')
    return redirect('finance:choice_shipment_list')
