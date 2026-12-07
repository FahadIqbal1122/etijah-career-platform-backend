"""Parent pays first, end to end in one run, with a discount code:
parent buys (code reserved, discounted price sent to the shop) -> shop's signed webhook says paid (code use made permanent,
parent emailed the child's link, nothing unlocked on the parent's side) -> parent page shows the child's link -> child opens the
link -> child redeems (needs consent and an assessment) -> plan unlocks on the CHILD's account -> parent emailed the report link
and the parent page shows it -> the link cannot be used by a second account.

The shop and the database are faked (FakeDB from test_parent_purchase); everything else is the real backend code.
Run from the backend folder:   python -m unittest discover -s tests -v
"""
import asyncio
import hashlib
import hmac
import json
import types
import unittest
from unittest import mock

from fastapi import BackgroundTasks, HTTPException

from test_parent_purchase import FakeDB, req
import main


class ParentFlowEndToEnd(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()
        self.sent = []
        self.reserve_calls = []

        def rpc(name, params):
            if name == 'reserve_discount_code':
                self.reserve_calls.append(params)
                self.db.tables.setdefault('discount_redemptions', []).append(
                    {'id': 'red-1', 'code_id': 'c1', 'user_id': params['p_user_id'], 'plan_code': params['p_plan_code'],
                     'status': 'reserved', 'order_ref': None})
                data = {'ok': True, 'redemption_id': 'red-1', 'code_id': 'c1', 'discount_type': 'percent',
                        'percent_off': 20, 'fixed_off_sar': None}
            else:   # record_hub_transaction: True = first time this order is seen as paid
                data = True
            return types.SimpleNamespace(execute=lambda: types.SimpleNamespace(data=data))
        self.db.rpc = rpc

        patches = [
            mock.patch.object(main, 'supabase', self.db),
            mock.patch.object(main.request_guard, 'allow', return_value=True),
            mock.patch.object(main, '_save_checkout_context'),
            mock.patch.object(main, '_owns_pathfinder', return_value=False),
            mock.patch.object(main, '_activate_plan'),
            mock.patch.object(main, '_prewarm_full_report'),
            mock.patch.object(main, '_send_meta_purchase_event'),
            mock.patch.object(main, '_send_payment_receipt'),
            mock.patch.object(main, 'HUB_API_KEY', 'k'),
            mock.patch.object(main, 'send_email', side_effect=lambda *a, **k: self.sent.append(a)),
        ]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.activate = self.mocks[4]
        shop = types.SimpleNamespace(raise_for_status=lambda: None,
                                     json=lambda: {"checkout_url": "https://pay.example/x", "order_ref": "ORD-1"})
        hp = mock.patch.object(main.httpx, 'post', return_value=shop)
        self.shop_post = hp.start()
        self.addCleanup(hp.stop)

    def row(self):
        return self.db.tables['parent_purchases'][0]

    def webhook(self, amount, status='paid'):
        payload = json.dumps({"external_user_id": "holder-1", "order_ref": "ORD-1", "plan_code": "pathfinder",
                              "amount": amount, "currency": "SAR", "status": status}).encode()
        sig = hmac.new(b"k", payload, hashlib.sha256).hexdigest()

        class R:
            headers = {"X-Hub-Signature": sig}
            async def body(self): return payload
        tasks = BackgroundTasks()
        out = asyncio.run(main.receive_hub_transaction(R(), tasks))
        for t in tasks.tasks:
            t.func(*t.args, **t.kwargs)
        return out

    def redeem(self, uid, consent=True):
        tasks = BackgroundTasks()
        out = main.redeem_gift(self.row()['token'], main.GiftRedeemRequest(consent=consent), tasks,
                               types.SimpleNamespace(id=uid, email=f'{uid}@example.com'))
        for t in tasks.tasks:
            if t.func is main.send_email:
                t.func(*t.args, **t.kwargs)
        return out

    def test_whole_flow_with_a_discount_code(self):
        # 1. Parent buys with a code (lowercase, spaces: normalised).
        body = main.ParentPurchaseRequest(parent_email='Mum@Example.com', child_first_name='Sara Ali', plan_code='pathfinder',
                                          locale='en', consent=True, discount_code=' save20 ', currency='SAR')
        out = main.create_parent_purchase(body, req())
        self.assertEqual(out, {"checkout_url": "https://pay.example/x"})
        self.assertEqual(len(self.reserve_calls), 1)
        self.assertEqual(self.reserve_calls[0]['p_code'], 'SAVE20')
        self.assertEqual(self.reserve_calls[0]['p_user_id'], 'holder-1')   # one use per parent email, via the holder account
        self.assertFalse(self.reserve_calls[0]['p_dry_run'])
        sent_to_shop = self.shop_post.call_args.kwargs['json']
        full, _ = main._resolve_price(main._NO_OWNER, 'pathfinder', main.PLAN_CATALOG['pathfinder'], 'SAR')
        self.assertAlmostEqual(sent_to_shop['amount'], round(full * 0.8, 2), places=2)
        self.assertEqual(sent_to_shop['external_user_id'], 'holder-1')
        self.assertIn('/en/parent/' + self.row()['parent_token'], sent_to_shop['return_url'])
        red = self.db.tables['discount_redemptions'][0]
        self.assertEqual((red['order_ref'], red['final_amount'], red['status']), ('ORD-1', sent_to_shop['amount'], 'reserved'))

        # 2. Before paying: the parent page waits and the child's link cannot be used yet.
        self.assertEqual(main.parent_status(self.row()['parent_token'])['status'], 'pending')
        self.assertNotIn('gift_url', main.parent_status(self.row()['parent_token']))
        self.assertEqual(main.gift_info(self.row()['token'])['status'], 'pending')
        self.db.tables.setdefault('assessment_responses', []).append({'id': 'resp-9', 'user_id': 'child-1'})
        with self.assertRaises(HTTPException) as e:
            self.redeem('child-1')
        self.assertEqual(e.exception.status_code, 402)

        # 3. The shop says paid: the code use becomes permanent, the parent gets the child's link, nothing unlocks yet.
        self.assertEqual(self.webhook(sent_to_shop['amount']), {"received": True})
        self.assertIsNotNone(self.row()['paid_at'])
        self.assertEqual(red['status'], 'redeemed')
        self.activate.assert_not_called()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], 'mum@example.com')
        child_link = '/en/start/' + self.row()['token']
        self.assertIn(child_link, self.sent[0][2])
        self.assertNotIn(self.row()['parent_token'], child_link)

        # A webhook retry changes nothing and sends no second email.
        self.webhook(sent_to_shop['amount'])
        self.assertEqual(len(self.sent), 1)
        self.activate.assert_not_called()

        # 4. The parent page now shows the child's link.
        st = main.parent_status(self.row()['parent_token'])
        self.assertEqual(st['status'], 'paid')
        self.assertTrue(st['gift_url'].endswith(child_link))
        self.assertNotIn('report_url', st)

        # 5. The child opens the link.
        info = main.gift_info(self.row()['token'])
        self.assertEqual((info['status'], info['child_first_name'], info['plan_name']), ('paid', 'Sara', 'Pathfinder'))

        # 6. The child must agree before anything unlocks.
        with self.assertRaises(HTTPException) as e:
            self.redeem('child-1', consent=False)
        self.assertEqual(e.exception.detail, 'consent_required')
        self.activate.assert_not_called()

        # 7. The child redeems: the plan unlocks on the CHILD's account, the parent is emailed the report link.
        self.assertEqual(self.redeem('child-1'), {"redeemed": True})
        self.activate.assert_called_once_with('child-1', 'pathfinder')
        self.assertEqual(self.row()['redeemed_by'], 'child-1')
        self.assertIsNotNone(self.row()['child_consent_at'])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1][0], 'mum@example.com')
        self.assertIn('/en/results/resp-9', self.sent[1][2])

        # 8. The parent page shows the report.
        st = main.parent_status(self.row()['parent_token'])
        self.assertEqual(st['status'], 'redeemed')
        self.assertTrue(st['report_url'].endswith('/en/results/resp-9'))

        # 9. The same child tapping again is harmless; another account cannot use the link.
        self.assertEqual(self.redeem('child-1'), {"redeemed": True, "already": True})
        self.db.tables['assessment_responses'].append({'id': 'resp-x', 'user_id': 'someone-else'})
        with self.assertRaises(HTTPException) as e:
            self.redeem('someone-else')
        self.assertEqual(e.exception.detail, 'link_used')
        self.activate.assert_called_once()   # still only the child

    def test_child_who_already_has_access_still_gets_the_parents_purchase_applied(self):
        # The gate now redeems a waiting parent link before checking access, so a child with a company seat or an earlier
        # purchase still uses the parent's payment, and the parent still gets the report link.
        main.create_parent_purchase(main.ParentPurchaseRequest(parent_email='mum@example.com', plan_code='pathfinder',
                                                               locale='ar', consent=True), req())
        self.webhook(99)
        self.db.tables.setdefault('assessment_responses', []).append({'id': 'resp-7', 'user_id': 'child-2'})
        with mock.patch.object(main, '_has_paid_access', return_value=True):
            self.assertEqual(self.redeem('child-2'), {"redeemed": True})
        self.activate.assert_called_once_with('child-2', 'pathfinder')
        self.assertIn('/ar/results/resp-7', self.sent[-1][2])
        self.assertTrue(main.parent_status(self.row()['parent_token'])['report_url'].endswith('/ar/results/resp-7'))

    def test_after_the_parent_link_no_company_seat_is_taken(self):
        # Once the parent's purchase unlocked Pathfinder, the org check reports "owned" and never claims a seat.
        claimed = []
        self.db.rpc = lambda name, params: claimed.append(name) or types.SimpleNamespace(execute=lambda: types.SimpleNamespace(data=[]))
        u = types.SimpleNamespace(id='child-1', email='kid@bigschool.edu', email_confirmed_at='2026-12-07T10:00:00+00:00')
        self.db.tables['org_domain_grants'] = []
        with mock.patch.object(main, '_org_offer_domains', return_value={'bigschool.edu'}), \
                mock.patch.object(main, '_owns_pathfinder', return_value=True):
            out = main._apply_org_grant(u)
        self.assertEqual(out['status'], 'owned')
        self.assertNotIn('claim_org_seat', claimed)

    def test_a_bad_code_stops_the_purchase_before_any_order(self):
        self.db.rpc = lambda name, params: types.SimpleNamespace(
            execute=lambda: types.SimpleNamespace(data={'ok': False, 'error': 'expired'}))
        body = main.ParentPurchaseRequest(parent_email='mum@example.com', plan_code='pathfinder', locale='en', consent=True,
                                          discount_code='OLD10')
        with self.assertRaises(HTTPException) as e:
            main.create_parent_purchase(body, req())
        self.assertEqual(e.exception.detail, 'discount_expired')
        self.shop_post.assert_not_called()
        self.assertNotIn('parent_purchases', self.db.tables)

    def test_shop_failure_gives_the_code_back(self):
        self.shop_post.side_effect = main.httpx.RequestError('down')
        body = main.ParentPurchaseRequest(parent_email='mum@example.com', plan_code='pathfinder', locale='en', consent=True,
                                          discount_code='SAVE20')
        with self.assertRaises(HTTPException):
            main.create_parent_purchase(body, req())
        self.assertEqual(self.db.tables['discount_redemptions'][0]['status'], 'released')
        self.assertNotIn('parent_purchases', self.db.tables)


if __name__ == '__main__':
    unittest.main()
