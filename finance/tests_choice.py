"""
finance/tests_choice.py
───────────────────────
M11 — Daraz Choice consignment, proved.

    1. The parser reads Daraz's real export and its totals match the portal.
    2. Sales come out of tranches oldest first; each unit splits exactly.
    3. Investor money is payable only from statements Daraz has paid.
    4. A refund goes back to the tranche its sale came from.
    5. Damage is carried by the tranche's owner.
    6. Every entry balances, and the trial balance stays at zero.

Run with:
    python manage.py test finance.tests_choice
"""

import io
from datetime import date
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from .choice import (
    create_product, send_shipment, undo_shipment,
    add_tranche, import_statements, investor_payable_account, investor_summaries,
    investor_summary, parse_statement, receive_settlement, record_damage,
    record_investor_funding, record_investor_payout, remove_tranche,
    undo_damage, undo_investor_movement, undo_settlement, unreceive_settlement,
)
from .exceptions import LedgerError
from .models import (
    Account, ChoiceOrderLine, ChoiceProduct, ChoiceSettlement, ChoiceShipment, ChoiceTranche,
    Investor, StockMovement, Transaction,
)
from .services import (
    receive_opening_stock, reverse_transaction, stock_valuation, trial_balance,
    variant_stock,
)

D = Decimal
HEADER = ['Country', 'Statement Number', 'Statement Period', 'Master order number',
          'Sub Order Number', 'Item ID', 'SKU ID', 'Seller SKU', 'Fee Type', 'Fee Name',
          'Pre-VAT Amount', 'VAT in Amount', 'Post-VAT Amount', 'Settlement Status', 'Send From']

REAL_STATEMENTS = Path(settings.BASE_DIR) / 'docs' / 'choice' / 'statements'


def make_statement(number, period, orders, status='Settlement in Progress'):
    """
    An .xlsx in Daraz's export layout. `orders` is a list of
    (sku_id, sub_order_no, buyer_price, service_fee, channel_fee).
    """
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HEADER)
    for sku, sub, price, service, channel in orders:
        base = ['BD', number, period, f'M{sub}', sub, f'I{sku}', sku, f'Seller_{sku}']
        ws.append(base + ['Transaction Fees', 'Shop Service Fee', '', '', str(service), status, '-'])
        ws.append(base + ['Delivered Orders', 'Product Price Paid By Buyer', '', '', str(price), status, '-'])
        ws.append(base + ['Advertising & Marketing Services', 'Channel Fee', '', '', str(channel), status, '-'])
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    buffer.name = f'{number}.xlsx'
    return buffer


def sale(sku, sub, price=149, service=-49, channel=-3.45):
    """A toothbrush-like unit: nets 149 − 49 − 3.45 = ৳96.55."""
    return (sku, sub, price, service, channel)


class ChoiceTestCase(TestCase):

    def setUp(self):
        call_command('seed_chart_of_accounts', stdout=io.StringIO())
        self.cash = Account.objects.get(code='1010')
        self.alice = Investor.objects.create(name='Alice')
        self.bob = Investor.objects.create(name='Bob')
        self.product = ChoiceProduct.objects.create(sku_id='111', seller_sku='Toothbrush')

    def week(self, n, orders, status='Settlement in Progress'):
        start = date(2026, 11, 2 + 7 * (n - 1))
        end = date(2026, 11, 8 + 7 * (n - 1))
        number = f'BDTEST-2026-{n:03d}-SUPPLIER'
        return make_statement(number, f'{start:%Y-%m-%d} - {end:%Y-%m-%d}', orders, status)

    def run_import(self, *files, **kwargs):
        return import_statements([(f, f.name) for f in files], **kwargs)

    def _tb_total(self):
        return sum((line.amount for txn in Transaction.objects.all() for line in txn.lines.all()),
                   D('0.00'))


# ══════════════════════════════════════════════════════════════════════════════
#  1. Reading the file
# ══════════════════════════════════════════════════════════════════════════════

class ParserTests(ChoiceTestCase):

    def test_groups_rows_into_one_unit_per_sub_order(self):
        parsed = parse_statement(self.week(1, [sale('111', 'S1'), sale('111', 'S2')]))
        self.assertEqual(len(parsed.sub_orders), 2)
        self.assertEqual(parsed.sub_orders[0].net, D('96.55'))
        self.assertEqual(parsed.gross, D('298.00'))
        self.assertEqual(parsed.net, D('193.10'))
        self.assertEqual(parsed.period_start, date(2026, 11, 2))

    def test_rejects_a_file_that_is_not_a_statement(self):
        import openpyxl
        wb = openpyxl.Workbook()
        wb.active.append(['Order', 'Amount'])
        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        with self.assertRaisesMessage(LedgerError, 'missing column'):
            parse_statement(buffer, 'orders.xlsx')

    def test_rejects_a_file_mixing_two_statements(self):
        f = self.week(1, [sale('111', 'S1')])
        import openpyxl
        wb = openpyxl.load_workbook(f)
        row = [c.value for c in wb.active[2]]
        row[1] = 'OTHER-STATEMENT'
        wb.active.append(row)
        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        with self.assertRaisesMessage(LedgerError, 'more than one statement'):
            parse_statement(buffer, 'mixed.xlsx')

    def test_real_statements_match_the_portal_payouts(self):
        """The four exports shared from the seller center, against the payouts it shows."""
        files = sorted(REAL_STATEMENTS.glob('*.xlsx')) if REAL_STATEMENTS.exists() else []
        if not files:
            self.skipTest('docs/choice/statements/ not present')
        portal = {
            'BDAWAOWWZ1-2026-045-SUPPLIER': D('10329.82'),
            'BDAWAOWWZ1-2026-046-SUPPLIER': D('16808.22'),
            'BDAWAOWWZ1-2026-047-SUPPLIER': D('10218.66'),
            'BDAWAOWWZ1-2026-048-SUPPLIER': D('5659.71'),
        }
        for path in files:
            with open(path, 'rb') as fh:
                parsed = parse_statement(fh, path.name)
            if parsed.statement_no in portal:
                self.assertEqual(parsed.net, portal[parsed.statement_no], parsed.statement_no)
                self.assertFalse(parsed.unknown_fee_names)


# ══════════════════════════════════════════════════════════════════════════════
#  2. FIFO and the split
# ══════════════════════════════════════════════════════════════════════════════

class FifoSplitTests(ChoiceTestCase):

    def setUp(self):
        super().setUp()
        self.a = add_tranche(product=self.product, investor=self.alice, quantity=2,
                             unit_cost=D('60'), profit_share_percent=D('50'))
        self.b = add_tranche(product=self.product, investor=self.bob, quantity=3,
                             unit_cost=D('58'), profit_share_percent=D('40'))

    def test_tranche_capital_is_booked_as_owed_to_the_investor(self):
        self.assertEqual(investor_payable_account(self.alice).balance(), D('120.00'))
        self.assertEqual(Account.objects.get(code='1310').balance(), D('294.00'))

    def test_first_tranche_runs_out_before_the_second_starts(self):
        self.run_import(self.week(1, [sale('111', f'S{i}') for i in range(3)]))
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual((self.a.qty_sold, self.a.qty_remaining), (2, 0))
        self.assertEqual((self.b.qty_sold, self.b.qty_remaining), (1, 2))

    def test_each_unit_splits_cost_plus_share_of_profit(self):
        self.run_import(self.week(1, [sale('111', f'S{i}') for i in range(3)]))
        alice_line = ChoiceOrderLine.objects.filter(tranche=self.a).first()
        # net 96.55, cost 60 → profit 36.55; Alice 50% = 18.28 (rounded half up)
        self.assertEqual(alice_line.investor_profit, D('18.28'))
        self.assertEqual(alice_line.investor_amount, D('78.28'))
        self.assertEqual(alice_line.own_profit, D('18.27'))
        bob_line = ChoiceOrderLine.objects.get(tranche=self.b)
        # net 96.55, cost 58 → profit 38.55; Bob 40% = 15.42
        self.assertEqual(bob_line.investor_amount, D('73.42'))
        self.assertEqual(bob_line.own_profit, D('23.13'))

    def test_statement_posts_one_balanced_entry(self):
        results, _ = self.run_import(self.week(1, [sale('111', f'S{i}') for i in range(3)]))
        settlement = results[0].settlement
        self.assertTrue(settlement.transaction.is_balanced)
        self.assertEqual(Account.objects.get(code='1220').balance(), D('289.65'))
        self.assertEqual(Account.objects.get(code='4030').balance(), D('447.00'))
        self.assertEqual(Account.objects.get(code='5190').balance(), D('157.35'))
        self.assertEqual(Account.objects.get(code='5010').balance(), D('178.00'))
        self.assertEqual(Account.objects.get(code='1310').balance(), D('116.00'))
        # Alice: 120 capital + 2 × 18.28 profit share
        self.assertEqual(investor_payable_account(self.alice).balance(), D('156.56'))
        self.assertEqual(self._tb_total(), D('0.00'))

    def test_statements_apply_oldest_first_whatever_order_they_are_chosen_in(self):
        later = self.week(2, [sale('111', 'S9')])
        earlier = self.week(1, [sale('111', 'S1'), sale('111', 'S2')])
        self.run_import(later, earlier)
        self.assertEqual(ChoiceOrderLine.objects.get(sub_order_no='S9').tranche, self.b)

    def test_an_older_statement_after_a_newer_one_is_refused(self):
        self.run_import(self.week(2, [sale('111', 'S9')]))
        with self.assertRaisesMessage(LedgerError, 'oldest first'):
            self.run_import(self.week(1, [sale('111', 'S1')]))

    def test_reimporting_only_updates_status(self):
        self.run_import(self.week(1, [sale('111', 'S1')]))
        results, _ = self.run_import(self.week(1, [sale('111', 'S1')], status='Settled'))
        self.assertEqual(results[0].outcome, 'status_updated')
        self.assertEqual(ChoiceSettlement.objects.get().daraz_status, 'settled')
        self.assertEqual(ChoiceOrderLine.objects.count(), 1)

    def test_reimporting_with_different_figures_is_refused(self):
        self.run_import(self.week(1, [sale('111', 'S1')]))
        with self.assertRaisesMessage(LedgerError, 'different figures'):
            self.run_import(self.week(1, [sale('111', 'S1', price=150)]))

    def test_selling_past_the_tranches_is_refused_and_nothing_imports(self):
        with self.assertRaisesMessage(LedgerError, 'more units than the tranches hold'):
            self.run_import(self.week(1, [sale('111', f'S{i}') for i in range(6)]))
        self.assertFalse(ChoiceSettlement.objects.exists())
        self.a.refresh_from_db()
        self.assertEqual(self.a.qty_sold, 0)

    def test_import_anyway_books_extra_units_as_ours_at_zero_cost(self):
        results, _ = self.run_import(self.week(1, [sale('111', f'S{i}') for i in range(6)]),
                                     allow_untracked=True)
        self.assertEqual(results[0].settlement.units_untracked, 1)
        extra = ChoiceOrderLine.objects.get(tranche__isnull=True)
        self.assertEqual((extra.unit_cost, extra.own_profit), (D('0.00'), D('96.55')))

    def test_new_products_are_kept_even_when_the_import_is_refused(self):
        with self.assertRaises(LedgerError):
            self.run_import(self.week(1, [sale('999', 'S1')]))
        self.assertTrue(ChoiceProduct.objects.filter(sku_id='999').exists())


# ══════════════════════════════════════════════════════════════════════════════
#  3. When investor money is payable
# ══════════════════════════════════════════════════════════════════════════════

class PayoutTests(ChoiceTestCase):

    def setUp(self):
        super().setUp()
        add_tranche(product=self.product, investor=self.alice, quantity=5,
                    unit_cost=D('60'), profit_share_percent=D('50'))
        results, _ = self.run_import(self.week(1, [sale('111', 'S1'), sale('111', 'S2')]))
        self.settlement = results[0].settlement

    def test_nothing_is_due_until_daraz_pays(self):
        summary = investor_summary(self.alice)
        self.assertEqual(summary['due'], D('0.00'))
        self.assertEqual(summary['earned_pending'], D('156.56'))
        with self.assertRaisesMessage(LedgerError, 'not payable yet'):
            record_investor_payout(investor=self.alice, amount=D('10'), account=self.cash)

    def test_receiving_the_payout_makes_the_share_due(self):
        receive_settlement(self.settlement, account=self.cash)
        self.assertEqual(self.cash.balance(), D('193.10'))
        self.assertEqual(Account.objects.get(code='1220').balance(), D('0.00'))
        self.assertEqual(investor_summary(self.alice)['due'], D('156.56'))

    def test_paying_more_than_is_due_is_refused(self):
        receive_settlement(self.settlement, account=self.cash)
        with self.assertRaises(LedgerError):
            record_investor_payout(investor=self.alice, amount=D('156.57'), account=self.cash)

    def test_payout_clears_what_is_due_and_reduces_what_we_owe(self):
        receive_settlement(self.settlement, account=self.cash)
        record_investor_payout(investor=self.alice, amount=D('156.56'), account=self.cash)
        summary = investor_summary(self.alice)
        self.assertEqual(summary['due'], D('0.00'))
        # What is left owed is her capital in the 3 unsold units.
        self.assertEqual(summary['ledger_owed'], D('180.00'))
        self.assertEqual(summary['capital_in_stock'], D('180.00'))

    def test_receipt_cannot_be_taken_back_once_the_investor_was_paid_from_it(self):
        receive_settlement(self.settlement, account=self.cash)
        movement = record_investor_payout(investor=self.alice, amount=D('100'), account=self.cash)
        with self.assertRaisesMessage(LedgerError, 'already been paid'):
            unreceive_settlement(self.settlement)
        undo_investor_movement(movement)
        unreceive_settlement(self.settlement)
        self.assertEqual(investor_summary(self.alice)['due'], D('0.00'))

    def test_choice_entries_cannot_be_reversed_from_the_ledger(self):
        with self.assertRaisesMessage(LedgerError, 'Daraz Choice'):
            reverse_transaction(self.settlement.transaction)

    def test_funding_adds_to_what_we_owe_the_investor(self):
        before = investor_payable_account(self.alice).balance()
        record_investor_funding(investor=self.alice, amount=D('500'), account=self.cash)
        self.assertEqual(investor_payable_account(self.alice).balance(), before + D('500'))

    def test_investor_summaries_query_count_does_not_grow_with_investors(self):
        others = [Investor.objects.create(name=f'I{i}') for i in range(5)]
        for investor in others:
            add_tranche(product=self.product, investor=investor, quantity=1,
                        unit_cost=D('10'), profit_share_percent=D('10'))
        with self.assertNumQueries(5):
            investor_summaries([self.alice])
        with self.assertNumQueries(5):
            investor_summaries([self.alice, self.bob] + others)


# ══════════════════════════════════════════════════════════════════════════════
#  4. Refunds, 5. damage, undo
# ══════════════════════════════════════════════════════════════════════════════

class RefundDamageUndoTests(ChoiceTestCase):

    def setUp(self):
        super().setUp()
        self.a = add_tranche(product=self.product, investor=self.alice, quantity=1,
                             unit_cost=D('60'), profit_share_percent=D('50'))
        self.b = add_tranche(product=self.product, investor=self.bob, quantity=5,
                             unit_cost=D('58'), profit_share_percent=D('40'))

    def test_refund_goes_back_to_the_tranche_the_sale_came_from(self):
        self.run_import(self.week(1, [sale('111', 'S1'), sale('111', 'S2')]))
        # S1 came from Alice's tranche; Bob's is now the one selling.
        self.run_import(self.week(2, [sale('111', 'S1', price=-149, service=49, channel=3.45)]))
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual((self.a.qty_sold, self.b.qty_sold), (0, 1))
        refund = ChoiceOrderLine.objects.get(kind='return')
        self.assertEqual(refund.tranche, self.a)
        self.assertEqual(refund.investor_amount, D('-78.28'))
        self.assertEqual(investor_summary(self.alice)['earned_pending'], D('0.00'))
        self.assertEqual(self._tb_total(), D('0.00'))

    def test_damage_is_carried_by_the_tranche_owner_fifo(self):
        before = investor_payable_account(self.alice).balance()
        record_damage(product=self.product, quantity=2, note='Crushed')
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual((self.a.qty_damaged, self.b.qty_damaged), (1, 1))
        self.assertEqual(investor_payable_account(self.alice).balance(), before - D('60.00'))
        self.assertEqual(investor_summary(self.alice)['capital_damaged'], D('60.00'))

    def test_damage_on_our_own_units_is_a_write_off(self):
        own = add_tranche(product=self.product, quantity=2, unit_cost=D('50'))
        record_damage(product=self.product, quantity=1, tranche=own)
        self.assertEqual(Account.objects.get(code='5170').balance(), D('50.00'))

    def test_damage_undo_restores_the_units(self):
        damage = record_damage(product=self.product, quantity=1)[0]
        undo_damage(damage)
        self.a.refresh_from_db()
        self.assertEqual(self.a.qty_remaining, 1)
        self.assertEqual(investor_payable_account(self.alice).balance(), D('60.00'))

    def test_undo_puts_units_back_and_allows_reimport(self):
        results, _ = self.run_import(self.week(1, [sale('111', 'S1'), sale('111', 'S2')]))
        undo_settlement(results[0].settlement)
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        self.assertEqual((self.a.qty_sold, self.b.qty_sold), (0, 0))
        self.assertEqual(Account.objects.get(code='1220').balance(), D('0.00'))
        self.run_import(self.week(1, [sale('111', 'S1'), sale('111', 'S2')]))
        self.assertEqual(ChoiceSettlement.objects.count(), 1)

    def test_only_the_newest_statement_can_be_undone(self):
        first, _ = self.run_import(self.week(1, [sale('111', 'S1')]))
        self.run_import(self.week(2, [sale('111', 'S2')]))
        with self.assertRaisesMessage(LedgerError, 'newest statement first'):
            undo_settlement(first[0].settlement)

    def test_received_statement_cannot_be_undone(self):
        results, _ = self.run_import(self.week(1, [sale('111', 'S1')]))
        receive_settlement(results[0].settlement, account=self.cash)
        with self.assertRaisesMessage(LedgerError, 'Take that back first'):
            undo_settlement(results[0].settlement)

    def test_tranche_with_sales_cannot_be_removed(self):
        self.run_import(self.week(1, [sale('111', 'S1')]))
        with self.assertRaisesMessage(LedgerError, 'have been sold'):
            remove_tranche(self.a)
        remove_tranche(self.b)
        self.assertEqual(investor_payable_account(self.bob).balance(), D('0.00'))


# ══════════════════════════════════════════════════════════════════════════════
#  Sending our own stock
# ══════════════════════════════════════════════════════════════════════════════

class FromStockTests(ChoiceTestCase):

    def setUp(self):
        super().setUp()
        from store.models import Category, Product, ProductVariant
        product = Product.objects.create(category=Category.objects.create(name='Care'), name='Toothbrush')
        self.variant = ProductVariant.objects.create(product=product, name='Blue', price=D('149'))
        receive_opening_stock(variant=self.variant, quantity=10, unit_cost=D('55'))
        self.product.variant = self.variant
        self.product.save()

    def test_units_leave_our_shelf_at_their_real_cost(self):
        tranche = add_tranche(product=self.product, investor=self.alice, quantity=4,
                              goods_source=ChoiceTranche.SOURCE_FROM_STOCK,
                              profit_share_percent=D('50'))
        self.assertEqual(tranche.unit_cost, D('55.00'))
        self.assertEqual(variant_stock(self.variant), 6)
        self.assertEqual(Account.objects.get(code='1310').balance(), D('220.00'))
        self.assertEqual(Account.objects.get(code='1300').balance(), D('330.00'))
        # The stock page compares shelf batches with the shelf account only.
        valuation = stock_valuation()
        self.assertEqual(valuation['ledger_value'], valuation['total_value'])

    def test_removing_the_tranche_puts_units_back_on_the_shelf(self):
        tranche = add_tranche(product=self.product, quantity=4,
                              goods_source=ChoiceTranche.SOURCE_FROM_STOCK)
        remove_tranche(tranche)
        self.assertEqual(variant_stock(self.variant), 10)
        self.assertEqual(Account.objects.get(code='1300').balance(), D('550.00'))
        self.assertEqual(Account.objects.get(code='1310').balance(), D('0.00'))

    def test_consignment_movement_cannot_be_undone_from_the_stock_screen(self):
        from .services import reverse_stock_movement
        add_tranche(product=self.product, quantity=1, goods_source=ChoiceTranche.SOURCE_FROM_STOCK)
        movement = StockMovement.objects.get(reason=StockMovement.REASON_CONSIGN)
        with self.assertRaisesMessage(LedgerError, 'Daraz Choice'):
            reverse_stock_movement(movement)

    def test_refuses_a_hand_made_account_on_a_choice_code(self):
        Account.objects.filter(code='5195').update(is_system=False, name='Courier Charges')
        tranche = add_tranche(product=self.product, investor=self.alice, quantity=2,
                              unit_cost=D('60'), profit_share_percent=D('50'))
        with self.assertRaisesMessage(LedgerError, 'created by hand'):
            import_statements([(f, f.name) for f in [self.week(1, [sale('111', 'S1')])]])
        tranche.refresh_from_db()
        self.assertEqual(tranche.qty_sold, 0)

    def test_needs_a_linked_product(self):
        other = ChoiceProduct.objects.create(sku_id='222')
        with self.assertRaisesMessage(LedgerError, 'not linked'):
            add_tranche(product=other, quantity=1, goods_source=ChoiceTranche.SOURCE_FROM_STOCK)


# ══════════════════════════════════════════════════════════════════════════════
#  Shipments — recording who funded what when goods go to Daraz
# ══════════════════════════════════════════════════════════════════════════════

class ShipmentTests(ChoiceTestCase):

    def setUp(self):
        super().setUp()
        self.lamp = create_product(sku_id='333', seller_sku='Lamp')

    def lines(self):
        return [
            {'product': self.product, 'investor': self.alice, 'quantity': 100,
             'unit_cost': D('60'), 'profit_share_percent': D('50')},
            {'product': self.product, 'investor': self.bob, 'quantity': 200,
             'unit_cost': D('58'), 'profit_share_percent': D('40')},
            {'product': self.lamp, 'investor': None, 'quantity': 20, 'unit_cost': D('300')},
        ]

    def test_one_shipment_creates_a_tranche_per_line_in_order(self):
        shipment = send_shipment(lines=self.lines(), reference='IB-7781', date=date(2026, 12, 1))
        tranches = list(self.product.tranches.order_by('sequence'))
        self.assertEqual([(t.investor, t.quantity) for t in tranches],
                         [(self.alice, 100), (self.bob, 200)])
        self.assertTrue(all(t.shipment == shipment for t in tranches))
        self.assertEqual(self.lamp.tranches.get().owner_name, 'AlphaCue')
        self.assertEqual(investor_payable_account(self.alice).balance(), D('6000.00'))

    def test_a_later_shipment_sells_after_the_earlier_one(self):
        send_shipment(lines=self.lines()[:1])
        send_shipment(lines=[{'product': self.product, 'investor': self.bob, 'quantity': 5,
                              'unit_cost': D('58'), 'profit_share_percent': D('40')}])
        self.assertEqual(self.product.tranches.order_by('sequence').last().investor, self.bob)

    def test_one_bad_line_refuses_the_whole_shipment(self):
        lines = self.lines()
        lines[2]['goods_source'] = ChoiceTranche.SOURCE_FROM_STOCK  # lamp is not linked to stock
        with self.assertRaisesMessage(LedgerError, 'Line 3'):
            send_shipment(lines=lines)
        self.assertFalse(ChoiceShipment.objects.exists())
        self.assertFalse(ChoiceTranche.objects.exists())

    def test_undo_removes_every_line_and_reverses_the_entries(self):
        shipment = send_shipment(lines=self.lines())
        undo_shipment(shipment)
        self.assertFalse(ChoiceTranche.objects.exists())
        self.assertEqual(Account.objects.get(code='1310').balance(), D('0.00'))
        self.assertEqual(investor_payable_account(self.alice).balance(), D('0.00'))

    def test_undo_is_refused_once_something_has_sold(self):
        shipment = send_shipment(lines=self.lines())
        self.run_import(self.week(1, [sale('111', 'S1')]))
        with self.assertRaisesMessage(LedgerError, 'have been sold'):
            undo_shipment(shipment)

    def test_duplicate_sku_is_refused(self):
        with self.assertRaisesMessage(LedgerError, 'already exists'):
            create_product(sku_id='333')

    def test_hand_made_product_is_matched_by_the_statement(self):
        send_shipment(lines=self.lines())
        self.run_import(self.week(1, [sale('333', 'L1', price=409, service=-59.01, channel=-12.08)]))
        self.assertEqual(ChoiceProduct.objects.filter(sku_id='333').count(), 1)
        self.assertEqual(ChoiceOrderLine.objects.get(sub_order_no='L1').product, self.lamp)


# ══════════════════════════════════════════════════════════════════════════════
#  Screens
# ══════════════════════════════════════════════════════════════════════════════

@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class ChoiceViewTests(ChoiceTestCase):

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user('boss', password='x', is_staff=True)
        self.client.force_login(self.user)
        add_tranche(product=self.product, investor=self.alice, quantity=5,
                    unit_cost=D('60'), profit_share_percent=D('50'))

    def upload(self, f, **extra):
        upload = SimpleUploadedFile(f.name, f.getvalue())
        return self.client.post(reverse('finance:choice_import'), {'files': [upload], **extra})

    def test_import_and_every_screen_renders(self):
        response = self.upload(self.week(1, [sale('111', 'S1')]))
        self.assertContains(response, 'Imported')
        settlement = ChoiceSettlement.objects.get()
        for url in [
            reverse('finance:choice_dashboard'),
            reverse('finance:choice_settlement_detail', args=[settlement.pk]),
            reverse('finance:choice_product_detail', args=[self.product.pk]),
            reverse('finance:choice_product_edit', args=[self.product.pk]),
            reverse('finance:choice_tranche_create', args=[self.product.pk]),
            reverse('finance:choice_damage_create', args=[self.product.pk]),
            reverse('finance:choice_investor_detail', args=[self.alice.pk]),
        ]:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_receive_then_pay_through_the_screens(self):
        self.upload(self.week(1, [sale('111', 'S1')]))
        settlement = ChoiceSettlement.objects.get()
        self.client.post(reverse('finance:choice_settlement_receive', args=[settlement.pk]),
                         {'account': self.cash.pk, 'date': '2026-11-10'})
        self.client.post(reverse('finance:choice_investor_money', args=[self.alice.pk]),
                         {'kind': 'payout', 'amount': '78.28', 'account': self.cash.pk,
                          'date': '2026-11-11', 'reference': 'bKash'})
        self.assertEqual(investor_summary(self.alice)['due'], D('0.00'))

    def test_refused_import_says_why(self):
        response = self.upload(self.week(1, [sale('999', 'S1')]), follow=True)
        self.assertContains(response, 'more units than the tranches hold')

    def test_add_tranche_through_the_screen(self):
        self.client.post(reverse('finance:choice_tranche_create', args=[self.product.pk]), {
            'investor': self.bob.pk, 'quantity': 200, 'goods_source': 'at_daraz',
            'unit_cost': '58', 'profit_share_percent': '40', 'start_date': '2026-11-01'})
        self.assertEqual(self.product.tranches.get(sequence=2).investor, self.bob)

    def test_send_to_daraz_through_the_screen(self):
        url = reverse('finance:choice_shipment_create')
        data = {
            'date': '2026-12-01', 'reference': 'IB-1', 'notes': '',
            'lines-TOTAL_FORMS': '3', 'lines-INITIAL_FORMS': '0',
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '60',
            'lines-0-product': self.product.pk, 'lines-0-investor': self.bob.pk,
            'lines-0-quantity': '200', 'lines-0-unit_cost': '58',
            'lines-0-profit_share_percent': '40', 'lines-0-goods_source': 'at_daraz',
            # Untouched rows: only the defaults the form rendered.
            'lines-1-profit_share_percent': '50', 'lines-1-goods_source': 'at_daraz',
            'lines-2-profit_share_percent': '50', 'lines-2-goods_source': 'at_daraz',
        }
        response = self.client.post(url, data)
        shipment = ChoiceShipment.objects.get()
        self.assertRedirects(response, reverse('finance:choice_shipment_detail', args=[shipment.pk]))
        self.assertEqual(shipment.tranches.get().investor, self.bob)
        for page in [reverse('finance:choice_shipment_list'),
                     reverse('finance:choice_shipment_detail', args=[shipment.pk]),
                     url + f'?investor={self.alice.pk}',
                     reverse('finance:choice_product_create'),
                     reverse('finance:investor_detail', args=[self.alice.pk])]:
            self.assertEqual(self.client.get(page).status_code, 200, page)

    def test_empty_shipment_is_refused(self):
        response = self.client.post(reverse('finance:choice_shipment_create'), {
            'date': '2026-12-01', 'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0',
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '60',
            'lines-0-profit_share_percent': '50', 'lines-0-goods_source': 'at_daraz'})
        self.assertContains(response, 'Add at least one product line')
        self.assertFalse(ChoiceShipment.objects.exists())

    def test_add_product_through_the_screen(self):
        self.client.post(reverse('finance:choice_product_create'), {'sku_id': '777', 'name': 'Night lamp'})
        self.assertTrue(ChoiceProduct.objects.filter(sku_id='777', name='Night lamp').exists())

    def test_staff_only(self):
        self.client.logout()
        response = self.client.get(reverse('finance:choice_dashboard'))
        self.assertEqual(response.status_code, 302)
