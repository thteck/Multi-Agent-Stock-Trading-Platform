import json
import unittest
from io import BytesIO
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

from alpaca import AlpacaError
import alpaca_watchlist as watchlists


KEYS = ("key", "secret")


def watchlist(*symbols):
    return dict(id="watchlist-id", name="DR1", assets=[dict(symbol=s) for s in symbols])


class WatchlistTests(unittest.TestCase):
    def test_missing_is_read_only_empty_state(self):
        with patch.object(watchlists, "_request", side_effect=watchlists._RequestError("missing", 404)) as request:
            result = watchlists.load_watchlist(KEYS)
        self.assertEqual(result, dict(id=None, name="DR1", assets=[], symbols=[], exists=False))
        request.assert_called_once_with("GET", watchlists._BY_NAME, KEYS)

    def test_ensure_preserves_existing_list_without_writing(self):
        with patch.object(watchlists, "_request", return_value=watchlist("AAPL", "BRK.B")) as request:
            result = watchlists.ensure_watchlist(KEYS)
        self.assertEqual(result["symbols"], ["AAPL", "BRK-B"])
        self.assertTrue(result["exists"])
        self.assertEqual(request.call_count, 1)

    def test_ensure_creates_exact_name_once(self):
        with patch.object(watchlists, "_request", side_effect=[
                watchlists._RequestError("missing", 404), watchlist()]) as request:
            result = watchlists.ensure_watchlist(KEYS)
        self.assertEqual(result["name"], "DR1")
        self.assertEqual(request.call_args.args,
                         ("POST", "/v2/watchlists", KEYS, {"name": "DR1", "symbols": []}))

    def test_create_conflict_or_timeout_reconciles_without_second_post(self):
        for error in (watchlists._RequestError("conflict", 422), watchlists._RequestError("timeout")):
            with self.subTest(error=str(error)), patch.object(watchlists, "_request", side_effect=[
                    watchlists._RequestError("missing", 404), error, watchlist("MSFT")]) as request:
                self.assertEqual(watchlists.ensure_watchlist(KEYS)["symbols"], ["MSFT"])
                self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "POST", "GET"])

    def test_unconfirmed_create_propagates_failure(self):
        with patch.object(watchlists, "_request", side_effect=[
                watchlists._RequestError("missing", 404), watchlists._RequestError("timeout"),
                watchlists._RequestError("missing", 404)]) as request, self.assertRaisesRegex(AlpacaError, "timeout"):
            watchlists.ensure_watchlist(KEYS)
        self.assertEqual(request.call_count, 3)

    def test_append_deduplicates_preserves_existing_and_maps_class_shares(self):
        with patch.object(watchlists, "_request", side_effect=[
                watchlist("MSFT"), watchlist("MSFT", "AAPL"), watchlist("MSFT", "AAPL", "BRK.B")]) as request:
            result = watchlists.add_symbols(["msft", "AAPL", "AAPL", "BRK-B", "BRK.B"], KEYS)
        self.assertEqual(result["symbols"], ["MSFT", "AAPL", "BRK-B"])
        self.assertEqual([call.args[3] for call in request.call_args_list[1:]],
                         [{"symbol": "AAPL"}, {"symbol": "BRK.B"}])
        self.assertTrue(all(call.args[1] == watchlists._BY_NAME for call in request.call_args_list))

    def test_append_timeout_reconciles_and_next_call_does_not_duplicate(self):
        with patch.object(watchlists, "_request", side_effect=[
                watchlist(), watchlists._RequestError("timeout"), watchlist("AAPL"), watchlist("AAPL")]) as request:
            self.assertEqual(watchlists.add_symbols(["AAPL"], KEYS)["symbols"], ["AAPL"])
            watchlists.add_symbols(["AAPL"], KEYS)
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "POST", "GET", "GET"])

    def test_failed_append_is_not_reported_as_success_or_blindly_repeated(self):
        with patch.object(watchlists, "_request", side_effect=[
                watchlist("MSFT"), watchlists._RequestError("timeout"), watchlist("MSFT")]) as request:
            with self.assertRaisesRegex(AlpacaError, "timeout"):
                watchlists.add_symbols(["AAPL"], KEYS)
        self.assertEqual([call.args[0] for call in request.call_args_list], ["GET", "POST", "GET"])

    def test_response_must_confirm_added_symbol(self):
        with patch.object(watchlists, "_request", return_value=watchlist("MSFT")), \
                self.assertRaisesRegex(AlpacaError, "did not confirm"):
            watchlists.add_symbols(["AAPL"], KEYS)

    def test_partial_batch_can_resume_from_broker_after_failure(self):
        with patch.object(watchlists, "_request", side_effect=[watchlist(), watchlist("AAPL"),
                watchlists._RequestError("failed"), watchlist("AAPL"),
                watchlist("AAPL"), watchlist("AAPL", "MSFT")]) as request:
            with self.assertRaisesRegex(AlpacaError, "failed"):
                watchlists.add_symbols(["AAPL", "MSFT"], KEYS)
            result = watchlists.add_symbols(["AAPL", "MSFT"], KEYS)
        self.assertEqual(result["symbols"], ["AAPL", "MSFT"])
        appended = [call.args[3]["symbol"] for call in request.call_args_list if call.args[0] == "POST"]
        self.assertEqual(appended, ["AAPL", "MSFT", "MSFT"])

    def test_transport_uses_paper_host_and_append_only_requests(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(json.dumps(watchlist("AAPL")).encode())
        with patch.object(watchlists, "build_opener", return_value=opener):
            watchlists._request("POST", watchlists._BY_NAME, KEYS, {"symbol": "AAPL"})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://paper-api.alpaca.markets/v2/watchlists:by_name?name=DR1")
        self.assertEqual(request.method, "POST")
        self.assertEqual(json.loads(request.data), {"symbol": "AAPL"})
        self.assertEqual(dict((k.lower(), v) for k, v in request.header_items())["apca-api-secret-key"], "secret")
        for method, path, body in (("DELETE", watchlists._BY_NAME, None),
                                  ("PUT", watchlists._BY_NAME, {"symbols": []}),
                                  ("GET", "https://example.com", None),
                                  ("POST", "/v2/orders", {"symbol": "AAPL"}),
                                  ("POST", watchlists._BY_NAME, {"symbol": "AAPL", "symbols": []})):
            with self.subTest(method=method, path=path), patch.object(watchlists, "build_opener") as build, \
                    self.assertRaises(AlpacaError):
                watchlists._request(method, path, KEYS, body)
            build.assert_not_called()

    def test_transport_failure_does_not_disclose_remote_body_or_credentials(self):
        for error in (HTTPError("url", 401, "secret", {}, BytesIO(b"secret")), URLError("secret"),
                      TimeoutError("secret")):
            opener = Mock()
            opener.open.side_effect = error
            with self.subTest(error=type(error).__name__), patch.object(watchlists, "build_opener", return_value=opener), \
                    self.assertRaises(AlpacaError) as caught:
                watchlists.load_watchlist(KEYS)
            self.assertNotIn("secret", str(caught.exception))

    def test_missing_credentials_and_non_404_errors_are_not_empty_success(self):
        with patch.object(watchlists, "credentials", side_effect=AlpacaError("missing credentials")), \
                patch.object(watchlists, "_request") as request, self.assertRaises(AlpacaError):
            watchlists.load_watchlist()
        request.assert_not_called()
        with patch.object(watchlists, "_request", side_effect=watchlists._RequestError("unauthorized", 401)), \
                self.assertRaisesRegex(AlpacaError, "unauthorized"):
            watchlists.load_watchlist(KEYS)

    def test_invalid_symbols_are_rejected_before_any_broker_request(self):
        for symbols in (None, "AAPL", ["AAPL&name=other"], ["AAPL\nHeader: x"], [""], [None]):
            with self.subTest(symbols=symbols), patch.object(watchlists, "_request") as request, \
                    self.assertRaises(AlpacaError):
                watchlists.add_symbols(symbols, KEYS)
            request.assert_not_called()

    def test_malformed_watchlist_is_not_treated_as_empty(self):
        for result in ({}, {"id": "id", "name": "DR1"}, {**watchlist(), "name": "Other"},
                       {**watchlist(), "assets": [None]}, {**watchlist(), "assets": [{"symbol": ""}]}):
            with self.subTest(result=result), patch.object(watchlists, "_request", return_value=result), \
                    self.assertRaises(AlpacaError):
                watchlists.load_watchlist(KEYS)

    def test_unsupported_assets_remain_in_broker_list(self):
        with patch.object(watchlists, "_request", return_value=watchlist("BTC/USD", "AAPL")) as request:
            result = watchlists.add_symbols(["AAPL"], KEYS)
        self.assertEqual(result["symbols"], ["AAPL"])
        self.assertEqual([asset["symbol"] for asset in result["assets"]], ["BTC/USD", "AAPL"])
        request.assert_called_once()


class SelectorWatchlistTests(unittest.TestCase):
    def setUp(self):
        self.names = watchlists.SELECTOR_WATCHLISTS
        self.daily = dict(name="DR1 Daily", id="day", assets=[])
        self.weekly = dict(name="DR1 Weekly", id="week", assets=[])
        self.plans = dict(plans=[dict(frame="weekly", symbol="BRK-B"),
                                 dict(frame="weekly", symbol="BRK.B"),
                                 dict(frame="daily", symbol="AAPL")])

    def test_reader_distinguishes_absent_list_from_published_empty_list(self):
        with patch.object(watchlists, "_request", side_effect=[
                watchlists._RequestError("missing", 404), self.weekly]) as request:
            self.assertEqual(watchlists.read_selector_watchlists(KEYS), {"weekly": []})
        self.assertEqual([c.args[0] for c in request.call_args_list], ["GET", "GET"])

    def test_create_and_replace_reconcile_additions_removals_and_class_shares(self):
        daily = dict(self.daily, assets=[dict(symbol="AAPL")])
        weekly = dict(self.weekly, assets=[dict(symbol="BRK.B")])
        with patch.object(watchlists, "_request", side_effect=[
                watchlists._RequestError("missing", 404),
                dict(self.weekly, assets=[dict(symbol="OLD")]), daily, weekly,
                daily, weekly]) as request:
            watchlists.publish_selector_watchlists(self.plans, KEYS)
            watchlists.publish_selector_watchlists(self.plans, KEYS)
        self.assertEqual([c.args[0] for c in request.call_args_list],
                         ["GET", "GET", "POST", "PUT", "GET", "GET"])
        self.assertEqual(request.call_args_list[2].args[1:], ("/v2/watchlists", KEYS,
                                                              dict(name=self.names["daily"], symbols=["AAPL"])))
        self.assertEqual(request.call_args_list[3].args[3], dict(name=self.names["weekly"], symbols=["BRK.B"]))

    def test_empty_complete_snapshot_clears_lists_and_reconciles_timeout(self):
        with patch.object(watchlists, "_request", side_effect=[
                dict(self.daily, assets=[dict(symbol="AAPL")]), self.weekly,
                watchlists._RequestError("timeout"), self.daily]) as request:
            watchlists.publish_selector_watchlists({"plans": []}, KEYS)
        self.assertEqual([c.args[0] for c in request.call_args_list], ["GET", "GET", "PUT", "GET"])
        self.assertEqual(request.call_args_list[2].args[3], dict(name="DR1 Daily", symbols=[]))

    def test_second_list_failure_resumes_without_rewriting_first(self):
        daily = dict(self.daily, assets=[dict(symbol="AAPL")])
        weekly = dict(self.weekly, assets=[dict(symbol="BRK.B")])
        with patch.object(watchlists, "_request", side_effect=[
                self.daily, self.weekly, daily, watchlists._RequestError("timeout"), self.weekly,
                daily, self.weekly, weekly]) as request:
            with self.assertRaisesRegex(AlpacaError, "timeout"):
                watchlists.publish_selector_watchlists(self.plans, KEYS)
            watchlists.publish_selector_watchlists(self.plans, KEYS)
        updates = [call.args[3]["name"] for call in request.call_args_list if call.args[0] == "PUT"]
        self.assertEqual(updates, ["DR1 Daily", "DR1 Weekly", "DR1 Weekly"])

    def test_unavailable_stocks_keep_membership_only_in_previous_frames(self):
        daily = dict(self.daily, assets=[dict(symbol="BRK.B"), dict(symbol="OLD")])
        weekly = dict(self.weekly, assets=[dict(symbol="MSFT"), dict(symbol="OLD")])
        updated_daily = dict(self.daily, assets=[dict(symbol="BRK.B"), dict(symbol="AAPL")])
        updated_weekly = dict(self.weekly, assets=[dict(symbol="MSFT")])
        with patch.object(watchlists, "_request", side_effect=[
                daily, weekly, updated_daily, updated_weekly]) as request:
            watchlists.publish_selector_watchlists(dict(plans=[dict(frame="daily", symbol="AAPL")]),
                                                  KEYS, unavailable=["brk-b", "MSFT", "XYZ"])
        self.assertEqual([call.args[3]["symbols"] for call in request.call_args_list[2:]],
                         [["AAPL", "BRK.B"], ["MSFT"]])
        for invalid in ("AAPL", None, ["/orders"]):
            with self.subTest(invalid=invalid), patch.object(watchlists, "_request") as request:
                with self.assertRaises(AlpacaError):
                    watchlists.publish_selector_watchlists(self.plans, KEYS, unavailable=invalid)
                request.assert_not_called()

    def test_broken_read_and_invalid_input_never_replace_a_list(self):
        with patch.object(watchlists, "_request", side_effect=[self.daily, {}]) as request:
            with self.assertRaises(AlpacaError):
                watchlists.publish_selector_watchlists(self.plans, KEYS)
            self.assertEqual([c.args[0] for c in request.call_args_list], ["GET", "GET"])
        for snapshot in (None, {}, {"plans": None}, {"plans": [dict(frame="monthly", symbol="AAPL")]},
                         {"plans": [dict(frame="daily", symbol="/orders")]}):
            with self.subTest(snapshot=snapshot), patch.object(watchlists, "_request") as request:
                with self.assertRaises(AlpacaError):
                    watchlists.publish_selector_watchlists(snapshot, KEYS)
                request.assert_not_called()

    def test_replace_transport_only_accepts_matching_managed_names(self):
        path = "/v2/watchlists:by_name?name=DR1+Daily"
        payload = dict(name="DR1 Daily", symbols=["AAPL"])
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(json.dumps(self.daily).encode())
        with patch.object(watchlists, "build_opener", return_value=opener):
            watchlists._request("PUT", path, KEYS, payload)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://paper-api.alpaca.markets" + path)
        self.assertEqual(request.method, "PUT")
        self.assertEqual(json.loads(request.data), payload)
        for path, name in ((watchlists._BY_NAME, "DR1 Daily"), (path, "DR1 Weekly"), (path, "DR1")):
            with self.subTest(path=path, name=name), self.assertRaises(AlpacaError):
                watchlists._request("PUT", path, KEYS, dict(payload, name=name))


if __name__ == "__main__":
    unittest.main()
