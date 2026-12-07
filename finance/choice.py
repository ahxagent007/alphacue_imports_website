"""
finance/choice.py
─────────────────
M11 — Daraz Choice consignment: stock at Daraz, weekly statements, and each
investor's share of what their units earned.

THE MODEL
─────────
Every Daraz Choice product has an ordered list of tranches:

    Toothbrush   #1  Investor A   100 pcs @ ৳60   50% of profit
                 #2  Investor B   200 pcs @ ৳58   40% of profit
                 #3  AlphaCue     150 pcs @ ৳58

A sold unit is taken from the oldest tranche with units left (FIFO). Its net —
what Daraz pays for it after every fee — is split:

    profit    = net − unit_cost
    investor  = unit_cost + profit × share%      (their money back, plus their cut)
    AlphaCue  = profit × (1 − share%)

Damaged or lost units are carried by the tranche's owner: an investor loses the
cost of those units, AlphaCue writes its own off.

THE STATEMENT FILE
──────────────────
Daraz's "Download" on My Statement gives one row per fee per sub-order:

    Product Price Paid By Buyer    149.00
    Shop Service Fee               -49.00
    Channel Fee                     -3.45

Each sub-order is one unit. Buyer price plus shop service fee is a fixed supply
price per SKU, so every unit's net is exact. A negative buyer price is a refund.

LEDGER
──────
    1220  Owed By Daraz Choice      what Daraz owes for imported statements
    1310  Stock at Daraz Choice     goods at Daraz, at tranche cost
    4030  Daraz Choice Sales        what buyers paid
    5190  Marketplace Fees          Daraz's fees
    5195  Investor Profit Share     the investors' cut of the profit
    2300-<id>  Owed to <investor>   per investor: capital in goods + profit − payouts

An investor's DUE amount comes only from statements whose money has actually
arrived (`ChoiceSettlement.received_date`). Statements still in progress show as
pending, never as payable.
"""

import logging
import warnings
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction as db_transaction
from django.db.models import Count, F, Q, Sum

from .exceptions import LedgerError
from .models import (
    Account, ChoiceDamage, ChoiceInvestorMovement, ChoiceOrderLine,
    ChoiceProduct, ChoiceSettlement, ChoiceShipment, ChoiceTranche, Investor, StockMovement,
    Transaction, TransactionLine, today,
)
from .services import (
    INVENTORY_CODE, COGS_CODE, STOCK_WRITE_OFF_CODE, ZERO, consume_stock,
    get_account as _get_standard_account, get_opening_balance_account, money, post_transaction,
    reverse_transaction, sync_variant_stock,
)

logger = logging.getLogger(__name__)

CHOICE_RECEIVABLE_CODE = '1220'
CHOICE_STOCK_CODE      = '1310'
CHOICE_SALES_CODE      = '4030'
MARKETPLACE_FEES_CODE  = '5190'
INVESTOR_SHARE_CODE    = '5195'
INVESTOR_PAYABLE_PREFIX = '2300'

BUYER_PRICE_FEE = 'Product Price Paid By Buyer'
KNOWN_FEE_NAMES = {BUYER_PRICE_FEE, 'Shop Service Fee', 'Channel Fee'}

REQUIRED_COLUMNS = (
    'Statement Number', 'Statement Period', 'Sub Order Number', 'SKU ID',
    'Fee Name', 'Post-VAT Amount', 'Settlement Status',
)

HUNDRED = Decimal('100')


# ══════════════════════════════════════════════════════════════════════════════
#  ACCOUNTS
# ══════════════════════════════════════════════════════════════════════════════

CHOICE_CODES = {CHOICE_RECEIVABLE_CODE, CHOICE_STOCK_CODE, CHOICE_SALES_CODE,
                MARKETPLACE_FEES_CODE, INVESTOR_SHARE_CODE}


def get_account(code, label=''):
    """
    The standard account for `code` — refusing one somebody created by hand.

    These codes were free before Daraz Choice existed. If an owner had already
    made, say, 5195 "Courier Charges" themselves, the seed command leaves it
    alone, and investor profit would quietly post into courier costs.
    """
    account = _get_standard_account(code, label)
    if code in CHOICE_CODES and not account.is_system:
        raise LedgerError(
            f'Account {code} is "{account.name}", which was created by hand — '
            f'Daraz Choice needs that code for {label or "its own account"}. Give '
            f'the existing account another code, then run seed_chart_of_accounts.'
        )
    return account


def investor_payable_account(investor, create=True):
    """What AlphaCue owes this investor for Daraz Choice. Created on first use."""
    code = f'{INVESTOR_PAYABLE_PREFIX}-{investor.pk}'
    account = Account.objects.filter(code=code).first()
    if account or not create:
        return account
    return Account.objects.create(
        code=code,
        name=f'Owed to {investor.name} — Daraz Choice',
        type=Account.TYPE_PAYABLE,
        description=f'Capital {investor.name} has in Daraz Choice goods, plus '
                    f'profit earned, less what has been paid out',
        party_type=Account.PARTY_INVESTOR,
        party_id=investor.pk,
    )


def _post(*, date, description, lines, source_id=None, created_by=None):
    """Post a Daraz Choice entry, dropping zero lines. Returns None if nothing is left."""
    totals = OrderedDict()
    memos = {}
    for account, amount, memo in lines:
        totals[account.pk] = totals.get(account.pk, ZERO) + money(amount)
        memos.setdefault(account.pk, (account, memo))

    prepared = [
        (memos[pk][0], amount, memos[pk][1])
        for pk, amount in totals.items() if amount != ZERO
    ]
    if not prepared:
        return None

    return post_transaction(
        date=date, description=description[:255], lines=prepared,
        source_type=Transaction.SOURCE_CHOICE, source_id=source_id,
        created_by=created_by,
    )


# ══════════════════════════════════════════════════════════════════════════════
#  READING THE STATEMENT FILE
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class ParsedSubOrder:
    sku_id: str
    item_id: str
    seller_sku: str
    master_order_no: str
    sub_order_no: str
    buyer_price: Decimal = ZERO
    fees: Decimal = ZERO

    @property
    def net(self):
        return self.buyer_price + self.fees

    @property
    def kind(self):
        if self.buyer_price > ZERO:
            return ChoiceOrderLine.KIND_SALE
        if self.buyer_price < ZERO:
            return ChoiceOrderLine.KIND_RETURN
        return ChoiceOrderLine.KIND_FEE


@dataclass
class ParsedStatement:
    statement_no: str
    period_start: object
    period_end: object
    daraz_status: str
    filename: str
    sub_orders: list = field(default_factory=list)
    unknown_fee_names: set = field(default_factory=set)
    row_count: int = 0

    @property
    def gross(self):
        return sum((s.buyer_price for s in self.sub_orders), ZERO)

    @property
    def fees(self):
        return sum((s.fees for s in self.sub_orders), ZERO)

    @property
    def net(self):
        return self.gross + self.fees


def _text(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _amount(value, where):
    try:
        return Decimal(_text(value) or '0')
    except InvalidOperation:
        raise LedgerError(f'{where}: "{value}" is not a number.')


def _parse_period(text, filename):
    try:
        start, end = [part.strip() for part in text.split(' - ')]
        return (datetime.strptime(start, '%Y-%m-%d').date(),
                datetime.strptime(end, '%Y-%m-%d').date())
    except ValueError:
        raise LedgerError(
            f'{filename}: statement period "{text}" is not in the expected '
            f'"YYYY-MM-DD - YYYY-MM-DD" form.'
        )


def parse_statement(fileobj, filename=''):
    """
    Read one Daraz Choice statement export (.xlsx) into sub-orders.

    Rejects a file that is not a statement export, or that mixes statements,
    rather than guessing — a wrong import moves investor money.
    """
    try:
        import openpyxl
    except ImportError:  # pragma: no cover — listed in requirements.txt
        raise LedgerError('openpyxl is not installed. Run: pip install openpyxl')

    name = filename or getattr(fileobj, 'name', '') or 'statement'
    try:
        with warnings.catch_warnings():
            # Daraz's export has no default style; openpyxl warns and copes.
            warnings.simplefilter('ignore', UserWarning)
            workbook = openpyxl.load_workbook(fileobj, read_only=True, data_only=True)
    except Exception:
        raise LedgerError(f'{name}: could not be opened as an Excel (.xlsx) file.')

    try:
        rows = workbook.worksheets[0].iter_rows(values_only=True)
        header = [_text(cell) for cell in next(rows, ())]
        missing = [col for col in REQUIRED_COLUMNS if col not in header]
        if missing:
            raise LedgerError(
                f'{name}: does not look like a Daraz Choice statement export — '
                f'missing column(s) {", ".join(missing)}. Use "Download" on '
                f'Finance → My Statement.'
            )
        index = {col: header.index(col) for col in header if col}

        def cell(row, col):
            position = index.get(col)
            return row[position] if position is not None and position < len(row) else None

        statement = None
        sub_orders = OrderedDict()

        for line_no, row in enumerate(rows, start=2):
            if not row or all(value in (None, '') for value in row):
                continue
            statement_no = _text(cell(row, 'Statement Number'))
            if statement is None:
                start, end = _parse_period(_text(cell(row, 'Statement Period')), name)
                status = _text(cell(row, 'Settlement Status')).lower()
                statement = ParsedStatement(
                    statement_no=statement_no, period_start=start, period_end=end,
                    daraz_status=(ChoiceSettlement.DARAZ_SETTLED if status == 'settled'
                                  else ChoiceSettlement.DARAZ_IN_PROGRESS),
                    filename=name,
                )
            elif statement_no != statement.statement_no:
                raise LedgerError(
                    f'{name}: holds more than one statement ({statement.statement_no} '
                    f'and {statement_no}). Export one statement per file.'
                )

            sku_id = _text(cell(row, 'SKU ID'))
            sub_no = _text(cell(row, 'Sub Order Number'))
            if not sku_id or not sub_no:
                raise LedgerError(
                    f'{name}, row {line_no}: has no SKU ID or sub-order number. '
                    f'Rows like this are not handled yet — send the file over.'
                )

            key = (sku_id, sub_no)
            sub = sub_orders.get(key)
            if sub is None:
                sub = sub_orders[key] = ParsedSubOrder(
                    sku_id=sku_id,
                    item_id=_text(cell(row, 'Item ID')),
                    seller_sku=_text(cell(row, 'Seller SKU')),
                    master_order_no=_text(cell(row, 'Master order number')),
                    sub_order_no=sub_no,
                )

            fee_name = _text(cell(row, 'Fee Name'))
            amount = _amount(cell(row, 'Post-VAT Amount'), f'{name}, row {line_no}')
            if fee_name == BUYER_PRICE_FEE:
                sub.buyer_price += amount
            else:
                sub.fees += amount
                if fee_name not in KNOWN_FEE_NAMES:
                    statement.unknown_fee_names.add(fee_name or '(blank)')
            statement.row_count += 1
    finally:
        workbook.close()

    if statement is None:
        raise LedgerError(f'{name}: has no rows.')

    for sub in sub_orders.values():
        sub.buyer_price = money(sub.buyer_price)
        sub.fees = money(sub.fees)
    statement.sub_orders = list(sub_orders.values())
    return statement


# ══════════════════════════════════════════════════════════════════════════════
#  PRODUCTS AND TRANCHES
# ══════════════════════════════════════════════════════════════════════════════

def ensure_products(statements):
    """Create a ChoiceProduct for every SKU in these statements we have not seen."""
    created = []
    for statement in statements:
        for sub in statement.sub_orders:
            product, was_created = ChoiceProduct.objects.get_or_create(
                sku_id=sub.sku_id,
                defaults={'item_id': sub.item_id, 'seller_sku': sub.seller_sku},
            )
            if was_created:
                created.append(product)
    return created


def open_tranches(product, lock=False):
    """This product's tranches with units left, in the order sales use them."""
    qs = ChoiceTranche.objects.filter(product=product).order_by('sequence', 'id')
    if lock:
        qs = qs.select_for_update()
    return [t for t in qs if t.qty_remaining > 0]


@db_transaction.atomic
def add_tranche(*, product, quantity, investor=None, unit_cost=None,
                profit_share_percent=ZERO, goods_source=ChoiceTranche.SOURCE_AT_DARAZ,
                start_date=None, notes='', shipment=None, created_by=None):
    """
    Put a block of units behind a product, at the back of its FIFO queue.

    `at_daraz`   — goods already at Daraz. Their value comes from the investor
                   (their capital is now in the goods) or, for AlphaCue's own
                   units, from opening balances.
    `from_stock` — goods taken out of our own stock now, FIFO, at what they
                   actually cost. The investor's cash, if any, is recorded
                   separately as funding.
    """
    quantity = int(quantity or 0)
    if quantity <= 0:
        raise LedgerError('Quantity must be more than zero.')

    percent = Decimal(profit_share_percent or 0)
    if investor is None:
        percent = ZERO
    if percent < ZERO or percent > HUNDRED:
        raise LedgerError('Profit share must be between 0 and 100%.')

    start_date = start_date or today()
    last = ChoiceTranche.objects.select_for_update().filter(product=product).order_by('-sequence').first()
    sequence = (last.sequence + 1) if last else 1

    movement = None
    if goods_source == ChoiceTranche.SOURCE_FROM_STOCK:
        if not product.variant_id:
            raise LedgerError(
                f'{product} is not linked to a product in your stock. Link it '
                f'first, or enter the units as already at Daraz.'
            )
        movement = consume_stock(
            variant=product.variant, quantity=quantity,
            reason=StockMovement.REASON_CONSIGN,
            reference=f'CHOICE-{product.sku_id}'[:60],
            date=start_date, note=f'Sent to Daraz Choice — tranche #{sequence}',
            created_by=created_by, post_cogs=False,
        )
        stock_cost = money(movement.total_cost)
        unit_cost = money(stock_cost / quantity)
        value = stock_cost
        counterpart = get_account(INVENTORY_CODE, 'Stock on Hand')
        memo = f'{quantity} x {product} sent to Daraz'
    elif goods_source == ChoiceTranche.SOURCE_AT_DARAZ:
        if unit_cost is None:
            raise LedgerError('Enter what each unit cost.')
        unit_cost = money(unit_cost)
        if unit_cost < ZERO:
            raise LedgerError('Cost cannot be negative.')
        value = money(unit_cost * quantity)
        counterpart = (investor_payable_account(investor) if investor
                       else get_opening_balance_account())
        memo = (f"{investor.name}'s capital in {quantity} x {product}" if investor
                else f'{quantity} x {product} already at Daraz')
    else:
        raise LedgerError('Choose where the goods came from.')

    tranche = ChoiceTranche.objects.create(
        product=product, investor=investor, sequence=sequence, quantity=quantity,
        unit_cost=unit_cost, profit_share_percent=percent, goods_source=goods_source,
        start_date=start_date, notes=notes, stock_movement=movement,
        shipment=shipment, created_by=created_by,
    )

    txn = None
    if value > ZERO:
        txn = _post(
            date=start_date,
            description=f'Daraz Choice stock — {product} #{sequence} ({tranche.owner_name})',
            lines=[
                (get_account(CHOICE_STOCK_CODE, 'Stock at Daraz Choice'), value, memo),
                (counterpart, -value, memo),
            ],
            source_id=tranche.pk, created_by=created_by,
        )
    if txn:
        ChoiceTranche.objects.filter(pk=tranche.pk).update(transaction=txn)
        tranche.transaction = txn
    if movement is not None:
        StockMovement.objects.filter(pk=movement.pk).update(transaction=txn)
    return tranche


def create_product(*, sku_id, seller_sku='', name='', item_id='', variant=None):
    """
    Add a Daraz Choice product by hand, before any statement mentions it — so
    its units can be recorded as sent the day they go.

    `sku_id` must be Daraz's SKU ID (Supply Chain → Manage Fulfillment SKU, or
    the "SKU ID" column of a statement): it is how statement lines find it.
    """
    sku_id = (sku_id or '').strip()
    if not sku_id:
        raise LedgerError("Enter Daraz's SKU ID.")
    if ChoiceProduct.objects.filter(sku_id=sku_id).exists():
        raise LedgerError(f'A product with SKU ID {sku_id} already exists.')
    return ChoiceProduct.objects.create(
        sku_id=sku_id, seller_sku=(seller_sku or '').strip(),
        name=(name or '').strip(), item_id=(item_id or '').strip(), variant=variant,
    )


@db_transaction.atomic
def send_shipment(*, lines, date=None, reference='', notes='', created_by=None):
    """
    Record goods sent to Daraz Choice, and who funded each part.

    `lines` is a list of dicts with the add_tranche arguments: product,
    quantity, investor (None for AlphaCue), unit_cost, profit_share_percent,
    goods_source. Each becomes a tranche at the back of its product's queue,
    so it sells after every earlier one. All or nothing: one bad line and the
    whole shipment is refused.
    """
    if not lines:
        raise LedgerError('Add at least one product to the shipment.')
    date = date or today()
    shipment = ChoiceShipment.objects.create(
        reference=(reference or '').strip()[:60], date=date,
        notes=(notes or '')[:255], created_by=created_by,
    )
    for number, line in enumerate(lines, start=1):
        try:
            add_tranche(
                product=line['product'], quantity=line['quantity'],
                investor=line.get('investor'), unit_cost=line.get('unit_cost'),
                profit_share_percent=line.get('profit_share_percent') or ZERO,
                goods_source=line.get('goods_source') or ChoiceTranche.SOURCE_AT_DARAZ,
                start_date=date, notes=shipment.reference, shipment=shipment,
                created_by=created_by,
            )
        except LedgerError as exc:
            raise LedgerError(f'Line {number} ({line["product"]}): {exc}')
    return shipment


def why_shipment_cannot_be_undone(shipment):
    for tranche in shipment.tranches.select_related('product'):
        blocked = why_tranche_cannot_be_removed(tranche)
        if blocked:
            return f'{tranche.product}: {blocked}'
    return ''


@db_transaction.atomic
def undo_shipment(shipment, *, reason='', created_by=None):
    """Take a whole shipment back — only while nothing in it has sold or been damaged."""
    shipment = ChoiceShipment.objects.select_for_update().get(pk=shipment.pk)
    blocked = why_shipment_cannot_be_undone(shipment)
    if blocked:
        raise LedgerError(blocked)
    for tranche in list(shipment.tranches.all()):
        remove_tranche(tranche, reason=reason or f'{shipment.label} undone', created_by=created_by)
    shipment.delete()


def why_tranche_cannot_be_removed(tranche):
    if tranche.qty_sold or tranche.order_lines.exists():
        return 'Units from it have been sold. Statements that used it would have to be undone first.'
    if tranche.qty_damaged or tranche.damages.exists():
        return 'Damage has been recorded against it. Undo the damage first.'
    return ''


@db_transaction.atomic
def remove_tranche(tranche, *, reason='', created_by=None):
    """Take back a tranche nothing has happened to. Stock sent from our shelves goes back."""
    tranche = ChoiceTranche.objects.select_for_update().get(pk=tranche.pk)
    blocked = why_tranche_cannot_be_removed(tranche)
    if blocked:
        raise LedgerError(blocked)

    if tranche.transaction_id and not tranche.transaction.is_reversed:
        reverse_transaction(tranche.transaction, reason=reason or 'Tranche removed',
                            created_by=created_by, force=True)

    movement = tranche.stock_movement
    if movement is not None:
        for consumption in movement.consumptions.select_related('batch'):
            give_back = consumption.qty_returnable
            if give_back <= 0:
                continue
            consumption.batch.qty_remaining += give_back
            consumption.batch.save(update_fields=['qty_remaining'])
            consumption.qty_returned += give_back
            consumption.save(update_fields=['qty_returned'])
        StockMovement.objects.create(
            variant=movement.variant, date=today(), quantity=-movement.quantity,
            reason=StockMovement.REASON_CONSIGN, reference=f'undo-{movement.pk}',
            note=(reason or 'Daraz Choice tranche removed — units back on the shelf')[:255],
            created_by=created_by,
        )
        sync_variant_stock(movement.variant)

    tranche.delete()


# ══════════════════════════════════════════════════════════════════════════════
#  IMPORTING STATEMENTS
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class ImportResult:
    statement: ParsedStatement
    settlement: ChoiceSettlement = None
    outcome: str = 'imported'          # imported | status_updated | unchanged
    untracked: dict = field(default_factory=dict)   # product → units


def _split(net, unit_cost, tranche):
    """(investor_profit, investor_amount, own_profit) for one line."""
    profit = net - unit_cost
    if tranche is None or tranche.is_own:
        return ZERO, ZERO, profit
    investor_profit = money(profit * tranche.profit_share_percent / HUNDRED)
    return investor_profit, unit_cost + investor_profit, profit - investor_profit


def _apply_statement(parsed, *, allow_untracked, created_by):
    existing = ChoiceSettlement.objects.filter(statement_no=parsed.statement_no).first()
    if existing:
        if (existing.net_payout != parsed.net
                or existing.lines.count() != len(parsed.sub_orders)):
            raise LedgerError(
                f'{parsed.statement_no} was already imported with different figures '
                f'(৳{existing.net_payout:,.2f} then, ৳{parsed.net:,.2f} now). Undo it '
                f'first if Daraz has revised it.'
            )
        if existing.daraz_status != parsed.daraz_status:
            existing.daraz_status = parsed.daraz_status
            existing.save(update_fields=['daraz_status'])
            return ImportResult(parsed, existing, 'status_updated')
        return ImportResult(parsed, existing, 'unchanged')

    later = ChoiceSettlement.objects.filter(period_start__gt=parsed.period_start).order_by('period_start').first()
    if later:
        raise LedgerError(
            f'{parsed.statement_no} ({parsed.period_start:%d %b}) is older than '
            f'{later.statement_no}, which is already imported. Statements must go in '
            f'oldest first so units come out of the right tranches — undo the later '
            f'ones, then import them all together.'
        )

    if parsed.net != parsed.gross + parsed.fees:  # pragma: no cover — arithmetic guard
        raise LedgerError(f'{parsed.statement_no} does not add up.')

    products = {p.sku_id: p for p in ChoiceProduct.objects.filter(
        sku_id__in={s.sku_id for s in parsed.sub_orders})}
    tranches = {
        product.pk: list(ChoiceTranche.objects.select_for_update()
                         .filter(product=product).order_by('sequence', 'id'))
        for product in products.values()
    }
    touched = {}

    settlement = ChoiceSettlement.objects.create(
        statement_no=parsed.statement_no, period_start=parsed.period_start,
        period_end=parsed.period_end, daraz_status=parsed.daraz_status,
        source_filename=parsed.filename[:200],
        gross_sales=parsed.gross, fees_total=parsed.fees, net_payout=parsed.net,
        created_by=created_by,
    )
    result = ImportResult(parsed, settlement)
    untracked = defaultdict(int)
    sold = returned = 0

    def line(sub, product, kind, tranche=None, unit_cost=ZERO, returned_sale=None):
        investor_profit, investor_amount, own_profit = _split(sub.net, unit_cost, tranche)
        return ChoiceOrderLine.objects.create(
            settlement=settlement, product=product, tranche=tranche, kind=kind,
            returned_sale=returned_sale,
            master_order_no=sub.master_order_no[:40], sub_order_no=sub.sub_order_no[:40],
            buyer_price=sub.buyer_price, fees=sub.fees, net=sub.net,
            unit_cost=unit_cost, investor_profit=investor_profit,
            investor_amount=investor_amount, own_profit=own_profit,
        )

    # Sales first, so a refund in the same week can find its sale.
    for sub in (s for s in parsed.sub_orders if s.kind == ChoiceOrderLine.KIND_SALE):
        product = products[sub.sku_id]
        head = next((t for t in tranches[product.pk] if t.qty_remaining > 0), None)
        if head is None:
            untracked[product] += 1
            line(sub, product, ChoiceOrderLine.KIND_SALE)
        else:
            head.qty_sold += 1
            touched[head.pk] = head
            line(sub, product, ChoiceOrderLine.KIND_SALE, head, head.unit_cost)
        sold += 1

    for sub in (s for s in parsed.sub_orders if s.kind == ChoiceOrderLine.KIND_RETURN):
        product = products[sub.sku_id]
        original = (ChoiceOrderLine.objects
                    .filter(product=product, kind=ChoiceOrderLine.KIND_SALE,
                            sub_order_no=sub.sub_order_no, returns__isnull=True)
                    .order_by('id').first())
        tranche = None
        if original is not None and original.tranche_id:
            tranche = next(t for t in tranches[product.pk] if t.pk == original.tranche_id)
        elif original is None:
            # Sold before we were tracking: give it back to the newest tranche
            # that has sold something — the units most recently in play.
            tranche = next((t for t in reversed(tranches[product.pk]) if t.qty_sold > 0), None)
        if tranche is not None:
            tranche.qty_sold -= 1
            touched[tranche.pk] = tranche
            line(sub, product, ChoiceOrderLine.KIND_RETURN, tranche, -tranche.unit_cost, original)
        else:
            line(sub, product, ChoiceOrderLine.KIND_RETURN, returned_sale=original)
        returned += 1

    for sub in (s for s in parsed.sub_orders if s.kind == ChoiceOrderLine.KIND_FEE):
        line(sub, products[sub.sku_id], ChoiceOrderLine.KIND_FEE)

    if untracked and not allow_untracked:
        detail = '; '.join(f'{p.display_name}: {n}' for p, n in untracked.items())
        raise LedgerError(
            f'{parsed.statement_no} sold more units than the tranches hold — {detail}. '
            f'Add tranches for these products, or tick "import anyway" to book the '
            f'extra units as AlphaCue\'s at zero cost.'
        )

    for tranche in touched.values():
        ChoiceTranche.objects.filter(pk=tranche.pk).update(qty_sold=tranche.qty_sold)

    ChoiceSettlement.objects.filter(pk=settlement.pk).update(
        units_sold=sold, units_returned=returned,
        units_untracked=sum(untracked.values()),
    )
    settlement.units_sold, settlement.units_returned = sold, returned
    settlement.units_untracked = sum(untracked.values())

    txn = _post_settlement(settlement, created_by=created_by)
    if txn:
        ChoiceSettlement.objects.filter(pk=settlement.pk).update(transaction=txn)
        settlement.transaction = txn

    result.untracked = dict(untracked)
    return result


def _post_settlement(settlement, created_by=None):
    """One entry for the whole statement: sales, fees, cost of goods, investor shares."""
    totals = settlement.lines.aggregate(cost=Sum('unit_cost'), share=Sum('investor_profit'))
    cost = money(totals['cost'] or ZERO)
    share = money(totals['share'] or ZERO)

    stock = get_account(CHOICE_STOCK_CODE, 'Stock at Daraz Choice')
    lines = [
        (get_account(CHOICE_RECEIVABLE_CODE, 'Owed By Daraz Choice'),
         settlement.net_payout, 'Net payout'),
        (get_account(MARKETPLACE_FEES_CODE, 'Marketplace Fees'),
         -settlement.fees_total, 'Daraz fees'),
        (get_account(CHOICE_SALES_CODE, 'Daraz Choice Sales'),
         -settlement.gross_sales, 'Paid by buyers'),
        (get_account(COGS_CODE, 'Cost of Goods Sold'), cost, 'Cost of units sold'),
        (stock, -cost, 'Units sold at Daraz'),
    ]
    if share:
        lines.append((get_account(INVESTOR_SHARE_CODE, 'Investor Profit Share'),
                      share, 'Investors\' share of profit'))
        per_investor = (settlement.lines.filter(tranche__investor__isnull=False)
                        .values('tranche__investor').annotate(total=Sum('investor_profit')))
        investors = Investor.objects.in_bulk([row['tranche__investor'] for row in per_investor])
        for row in per_investor:
            investor = investors[row['tranche__investor']]
            lines.append((investor_payable_account(investor), -money(row['total']),
                          f'Profit share — {settlement.statement_no}'))

    return _post(
        date=settlement.period_end,
        description=f'Daraz Choice statement {settlement.statement_no}',
        lines=lines, source_id=settlement.pk, created_by=created_by,
    )


def import_statements(files, *, allow_untracked=False, created_by=None):
    """
    Import one or more statement files, oldest first, all or nothing.

    `files` is a list of (fileobj, filename). Products the files mention that we
    have not seen are created even when the import itself is refused, so their
    tranches can be added before trying again. Returns (results, new_products).
    """
    parsed = [parse_statement(fileobj, filename) for fileobj, filename in files]
    numbers = [p.statement_no for p in parsed]
    duplicates = {n for n in numbers if numbers.count(n) > 1}
    if duplicates:
        raise LedgerError(f'The same statement was chosen twice: {", ".join(sorted(duplicates))}.')
    parsed.sort(key=lambda p: (p.period_start, p.statement_no))

    new_products = ensure_products(parsed)

    with db_transaction.atomic():
        results = [
            _apply_statement(p, allow_untracked=allow_untracked, created_by=created_by)
            for p in parsed
        ]
    return results, new_products


# ══════════════════════════════════════════════════════════════════════════════
#  RECEIVING DARAZ'S MONEY, AND UNDOING
# ══════════════════════════════════════════════════════════════════════════════

@db_transaction.atomic
def receive_settlement(settlement, *, account, date=None, created_by=None):
    """Daraz paid this statement into `account`. Investor shares in it become due."""
    settlement = ChoiceSettlement.objects.select_for_update().get(pk=settlement.pk)
    if settlement.is_received:
        raise LedgerError(f'{settlement.statement_no} is already marked as received.')
    if account.type not in Account.MONEY_TYPES:
        raise LedgerError(f'{account} is not a cash, bank or mobile money account.')

    date = date or today()
    amount = settlement.net_payout
    txn = _post(
        date=date, description=f'Daraz Choice payout — {settlement.statement_no}',
        lines=[
            (account, amount, settlement.statement_no),
            (get_account(CHOICE_RECEIVABLE_CODE, 'Owed By Daraz Choice'), -amount,
             settlement.statement_no),
        ],
        source_id=settlement.pk, created_by=created_by,
    )
    settlement.received_date = date
    settlement.received_into = account
    settlement.receipt_transaction = txn
    settlement.daraz_status = ChoiceSettlement.DARAZ_SETTLED
    settlement.save(update_fields=['received_date', 'received_into',
                                   'receipt_transaction', 'daraz_status'])
    return settlement


@db_transaction.atomic
def unreceive_settlement(settlement, *, reason='', created_by=None):
    """Take back a payout recorded by mistake — unless investors have already been paid from it."""
    settlement = ChoiceSettlement.objects.select_for_update().get(pk=settlement.pk)
    if not settlement.is_received:
        raise LedgerError(f'{settlement.statement_no} is not marked as received.')

    from_this = (settlement.lines.filter(tranche__investor__isnull=False)
                 .values('tranche__investor').annotate(total=Sum('investor_amount')))
    for row in from_this:
        investor = Investor.objects.get(pk=row['tranche__investor'])
        if investor_summary(investor)['due'] - row['total'] < ZERO:
            raise LedgerError(
                f'{investor.name} has already been paid out of this statement\'s money. '
                f'Undo that payout first.'
            )

    if settlement.receipt_transaction_id and not settlement.receipt_transaction.is_reversed:
        reverse_transaction(settlement.receipt_transaction, reason=reason or 'Payout taken back',
                            created_by=created_by, force=True)
    settlement.received_date = None
    settlement.received_into = None
    settlement.receipt_transaction = None
    settlement.save(update_fields=['received_date', 'received_into', 'receipt_transaction'])
    return settlement


def why_settlement_cannot_be_undone(settlement):
    if settlement.is_received:
        return 'Daraz\'s payment for it is recorded. Take that back first.'
    later = ChoiceSettlement.objects.filter(
        Q(period_start__gt=settlement.period_start)
        | Q(period_start=settlement.period_start, pk__gt=settlement.pk)
    ).order_by('period_start').first()
    if later:
        return (f'{later.statement_no} came after it and drew on the same tranches. '
                f'Undo the newest statement first.')
    return ''


@db_transaction.atomic
def undo_settlement(settlement, *, reason='', created_by=None):
    """Take a statement back out: units return to their tranches, the entry is reversed."""
    settlement = ChoiceSettlement.objects.select_for_update().get(pk=settlement.pk)
    blocked = why_settlement_cannot_be_undone(settlement)
    if blocked:
        raise LedgerError(blocked)

    counts = (settlement.lines.filter(tranche__isnull=False)
              .values('tranche').annotate(
                  sold=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_SALE)),
                  returned=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_RETURN))))
    for row in counts:
        ChoiceTranche.objects.filter(pk=row['tranche']).update(
            qty_sold=F('qty_sold') - row['sold'] + row['returned'])

    if settlement.transaction_id and not settlement.transaction.is_reversed:
        reverse_transaction(settlement.transaction,
                            reason=reason or f'{settlement.statement_no} undone',
                            created_by=created_by, force=True)
    settlement.delete()


# ══════════════════════════════════════════════════════════════════════════════
#  DAMAGE
# ══════════════════════════════════════════════════════════════════════════════

@db_transaction.atomic
def record_damage(*, product, quantity, date=None, note='', tranche=None, created_by=None):
    """
    Units damaged or lost at Daraz. Taken FIFO from the open tranches unless a
    tranche is named; each tranche's owner carries the cost of its own units.
    """
    quantity = int(quantity or 0)
    if quantity <= 0:
        raise LedgerError('Quantity must be more than zero.')
    date = date or today()

    if tranche is not None:
        if tranche.product_id != product.pk:
            raise LedgerError('That tranche belongs to another product.')
        candidates = [ChoiceTranche.objects.select_for_update().get(pk=tranche.pk)]
    else:
        candidates = open_tranches(product, lock=True)

    available = sum(t.qty_remaining for t in candidates)
    if quantity > available:
        raise LedgerError(f'Only {available} unit(s) of {product} are left in its tranches.')

    stock = get_account(CHOICE_STOCK_CODE, 'Stock at Daraz Choice')
    damages = []
    outstanding = quantity
    for t in candidates:
        if outstanding <= 0:
            break
        take = min(outstanding, t.qty_remaining)
        if take <= 0:
            continue
        t.qty_damaged += take
        t.save(update_fields=['qty_damaged'])
        damage = ChoiceDamage.objects.create(
            tranche=t, date=date, quantity=take, note=note, created_by=created_by)
        value = money(t.unit_cost * take)
        carrier = (investor_payable_account(t.investor) if t.investor_id
                   else get_account(STOCK_WRITE_OFF_CODE, 'Stock Write-off & Damage'))
        txn = _post(
            date=date,
            description=f'Daraz Choice damage — {take} x {product} ({t.owner_name})',
            lines=[(carrier, value, note or 'Damaged at Daraz'),
                   (stock, -value, f'{take} x {product}')],
            source_id=damage.pk, created_by=created_by,
        )
        if txn:
            ChoiceDamage.objects.filter(pk=damage.pk).update(transaction=txn)
            damage.transaction = txn
        damages.append(damage)
        outstanding -= take
    return damages


@db_transaction.atomic
def undo_damage(damage, *, reason='', created_by=None):
    damage = ChoiceDamage.objects.select_for_update().get(pk=damage.pk)
    ChoiceTranche.objects.filter(pk=damage.tranche_id).update(
        qty_damaged=F('qty_damaged') - damage.quantity)
    if damage.transaction_id and not damage.transaction.is_reversed:
        reverse_transaction(damage.transaction, reason=reason or 'Damage taken back',
                            created_by=created_by, force=True)
    damage.delete()


# ══════════════════════════════════════════════════════════════════════════════
#  INVESTORS
# ══════════════════════════════════════════════════════════════════════════════

def _earned_by_investor(investor_ids=None):
    """{investor_id: {'received': x, 'pending': y, 'units': n}} in one query."""
    qs = ChoiceOrderLine.objects.filter(tranche__investor__isnull=False)
    if investor_ids is not None:
        qs = qs.filter(tranche__investor__in=investor_ids)
    rows = qs.values('tranche__investor').annotate(
        received=Sum('investor_amount', filter=Q(settlement__received_date__isnull=False)),
        pending=Sum('investor_amount', filter=Q(settlement__received_date__isnull=True)),
        profit=Sum('investor_profit'),
        sold=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_SALE)),
        returned=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_RETURN)),
    )
    return {row['tranche__investor']: row for row in rows}


def _movements_by_investor(investor_ids=None):
    qs = ChoiceInvestorMovement.objects.filter(
        Q(transaction__isnull=True) | Q(transaction__is_reversed=False))
    if investor_ids is not None:
        qs = qs.filter(investor__in=investor_ids)
    rows = qs.values('investor').annotate(
        paid=Sum('amount', filter=Q(kind=ChoiceInvestorMovement.KIND_PAYOUT)),
        funded=Sum('amount', filter=Q(kind=ChoiceInvestorMovement.KIND_FUNDING)),
    )
    return {row['investor']: row for row in rows}


def _tranche_capital_by_investor(investor_ids=None):
    qs = ChoiceTranche.objects.filter(investor__isnull=False)
    if investor_ids is not None:
        qs = qs.filter(investor__in=investor_ids)
    out = defaultdict(lambda: {'in_stock': ZERO, 'damaged': ZERO, 'units_left': 0, 'tranches': 0})
    for t in qs:
        row = out[t.investor_id]
        row['in_stock'] += t.unit_cost * t.qty_remaining
        row['damaged'] += t.unit_cost * t.qty_damaged
        row['units_left'] += t.qty_remaining
        row['tranches'] += 1
    return out


def investor_summaries(investors):
    """Daraz Choice position for each investor, in a fixed number of queries."""
    investors = list(investors)
    ids = [i.pk for i in investors]
    earned = _earned_by_investor(ids)
    moved = _movements_by_investor(ids)
    capital = _tranche_capital_by_investor(ids)
    accounts = {a.party_id: a for a in Account.objects.filter(
        code__in=[f'{INVESTOR_PAYABLE_PREFIX}-{pk}' for pk in ids])}
    # Payable accounts are credit-natured: what we owe is minus the raw sum.
    owed = {
        row['account']: -money(row['total'] or ZERO)
        for row in TransactionLine.objects.filter(account__in=accounts.values())
        .values('account').annotate(total=Sum('amount'))
    }

    summaries = []
    for investor in investors:
        e = earned.get(investor.pk, {})
        m = moved.get(investor.pk, {})
        c = capital[investor.pk]
        received = money(e.get('received') or ZERO)
        paid = money(m.get('paid') or ZERO)
        account = accounts.get(investor.pk)
        summaries.append({
            'investor': investor,
            'earned_received': received,
            'earned_pending': money(e.get('pending') or ZERO),
            'profit': money(e.get('profit') or ZERO),
            'units_sold': (e.get('sold') or 0) - (e.get('returned') or 0),
            'paid': paid,
            'funded': money(m.get('funded') or ZERO),
            'due': received - paid,
            'capital_in_stock': money(c['in_stock']),
            'capital_damaged': money(c['damaged']),
            'units_left': c['units_left'],
            'tranche_count': c['tranches'],
            'account': account,
            'ledger_owed': owed.get(account.pk, ZERO) if account else ZERO,
        })
    return summaries


def investor_summary(investor):
    return investor_summaries([investor])[0]


@db_transaction.atomic
def record_investor_funding(*, investor, amount, account, date=None, reference='', created_by=None):
    """The investor sent cash to fund Daraz Choice units."""
    return _record_movement(ChoiceInvestorMovement.KIND_FUNDING, investor=investor,
                            amount=amount, account=account, date=date,
                            reference=reference, created_by=created_by)


@db_transaction.atomic
def record_investor_payout(*, investor, amount, account, date=None, reference='', created_by=None):
    """Pay an investor what their units have earned, out of statements Daraz has paid."""
    amount = money(amount)
    due = investor_summary(investor)['due']
    if amount > due:
        raise LedgerError(
            f'{investor.name} is due ৳{due:,.2f} from statements Daraz has paid. '
            f'Money from statements still in progress is not payable yet.'
        )
    return _record_movement(ChoiceInvestorMovement.KIND_PAYOUT, investor=investor,
                            amount=amount, account=account, date=date,
                            reference=reference, created_by=created_by)


def _record_movement(kind, *, investor, amount, account, date, reference, created_by):
    amount = money(amount)
    if amount <= ZERO:
        raise LedgerError('Enter a positive amount.')
    if account.type not in Account.MONEY_TYPES:
        raise LedgerError(f'{account} is not a cash, bank or mobile money account.')
    date = date or today()
    payable = investor_payable_account(investor)

    movement = ChoiceInvestorMovement.objects.create(
        investor=investor, kind=kind, date=date, amount=amount, account=account,
        reference=reference, created_by=created_by)

    if kind == ChoiceInvestorMovement.KIND_PAYOUT:
        lines = [(payable, amount, reference or 'Payout'), (account, -amount, reference)]
        description = f'Daraz Choice payout to {investor.name}'
    else:
        lines = [(account, amount, reference or 'Funding'), (payable, -amount, reference)]
        description = f'Daraz Choice funding from {investor.name}'

    txn = _post(date=date, description=description, lines=lines,
                source_id=movement.pk, created_by=created_by)
    ChoiceInvestorMovement.objects.filter(pk=movement.pk).update(transaction=txn)
    movement.transaction = txn
    return movement


@db_transaction.atomic
def undo_investor_movement(movement, *, reason='', created_by=None):
    movement = ChoiceInvestorMovement.objects.select_for_update().get(pk=movement.pk)
    if movement.is_reversed:
        raise LedgerError('That entry has already been undone.')
    reverse_transaction(movement.transaction, reason=reason or 'Undone',
                        created_by=created_by, force=True)
    return movement


# ══════════════════════════════════════════════════════════════════════════════
#  OVERVIEW
# ══════════════════════════════════════════════════════════════════════════════

def product_rows():
    """Every product with its tranche totals and units sold, for the overview table."""
    products = ChoiceProduct.objects.select_related('variant__product').annotate(
        tranche_count=Count('tranches', distinct=True),
    )
    tranche_totals = {
        row['product']: row for row in ChoiceTranche.objects.values('product').annotate(
            quantity=Sum('quantity'), sold=Sum('qty_sold'), damaged=Sum('qty_damaged'))
    }
    untracked = {
        row['product']: row['n'] for row in ChoiceOrderLine.objects.filter(
            kind=ChoiceOrderLine.KIND_SALE, tranche__isnull=True,
        ).values('product').annotate(n=Count('id'))
    }
    current = {}
    for t in ChoiceTranche.objects.select_related('investor').order_by('product', 'sequence', 'id'):
        if t.qty_remaining > 0 and t.product_id not in current:
            current[t.product_id] = t

    rows = []
    for product in products:
        totals = tranche_totals.get(product.pk, {})
        quantity = totals.get('quantity') or 0
        sold = totals.get('sold') or 0
        damaged = totals.get('damaged') or 0
        rows.append({
            'product': product,
            'quantity': quantity,
            'sold': sold,
            'damaged': damaged,
            'remaining': quantity - sold - damaged,
            'untracked': untracked.get(product.pk, 0),
            'current': current.get(product.pk),
        })
    rows.sort(key=lambda r: (r['remaining'] > 0, r['product'].display_name))
    return rows


def overview():
    remaining_units = sum(
        t.qty_remaining for t in ChoiceTranche.objects.only('quantity', 'qty_sold', 'qty_damaged'))
    stock = Account.objects.filter(code=CHOICE_STOCK_CODE).first()
    receivable = Account.objects.filter(code=CHOICE_RECEIVABLE_CODE).first()
    investors = Investor.objects.filter(choice_tranches__isnull=False).distinct()
    summaries = investor_summaries(investors)
    return {
        'stock_value': stock.balance() if stock else ZERO,
        'stock_units': remaining_units,
        'owed_by_daraz': receivable.balance() if receivable else ZERO,
        'investor_due': sum((s['due'] for s in summaries), ZERO),
        'investor_pending': sum((s['earned_pending'] for s in summaries), ZERO),
        'untracked_units': ChoiceOrderLine.objects.filter(
            kind=ChoiceOrderLine.KIND_SALE, tranche__isnull=True).count(),
        'accounts_ready': bool(stock and receivable),
    }


def settlement_breakdown(settlement):
    """Per-product and per-owner totals for one statement."""
    by_product = list(
        settlement.lines.values('product', 'product__name', 'product__seller_sku', 'product__sku_id')
        .annotate(
            sold=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_SALE)),
            returned=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_RETURN)),
            untracked=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_SALE, tranche__isnull=True)),
            gross=Sum('buyer_price'), fees=Sum('fees'), net=Sum('net'),
            cost=Sum('unit_cost'), investor=Sum('investor_amount'), own=Sum('own_profit'),
        ).order_by('-net'))
    by_owner = list(
        settlement.lines.values('tranche__investor', 'tranche__investor__name')
        .annotate(units=Count('id', filter=Q(kind=ChoiceOrderLine.KIND_SALE))
                  - Count('id', filter=Q(kind=ChoiceOrderLine.KIND_RETURN)),
                  net=Sum('net'), cost=Sum('unit_cost'),
                  investor_profit=Sum('investor_profit'),
                  investor_amount=Sum('investor_amount'), own=Sum('own_profit'))
        .order_by('tranche__investor__name'))
    return {'by_product': by_product, 'by_owner': by_owner}
