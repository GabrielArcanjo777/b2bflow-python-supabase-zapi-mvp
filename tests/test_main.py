import base64
import contextlib
import io
import json
import os
import unittest
from unittest.mock import Mock, patch

import requests

import main


def jwt_with_role(role: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"role": role}).encode()).decode()
    return f"header.{payload.rstrip('=')}.signature"


class EnvironmentTests(unittest.TestCase):
    def test_boolean_values_are_parsed_explicitly(self) -> None:
        for value in ("true", "1", "yes", "sim"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"FLAG": value}, clear=True),
            ):
                self.assertTrue(main.get_bool_env("FLAG", default=False))

        for value in ("false", "0", "no", "não"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"FLAG": value}, clear=True),
            ):
                self.assertFalse(main.get_bool_env("FLAG", default=True))

    def test_invalid_boolean_fails_closed(self) -> None:
        with patch.dict(os.environ, {"DRY_RUN": "treu"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "booleano explícito"):
                main.get_bool_env("DRY_RUN", default=True)

    def test_publishable_and_anon_keys_are_rejected(self) -> None:
        for key in ("sb_publishable_example", jwt_with_role("anon")):
            with self.subTest(key=key):
                with self.assertRaisesRegex(RuntimeError, "publishable/anon"):
                    main.validate_supabase_backend_key(key)

    def test_key_with_unexpected_payload_does_not_crash(self) -> None:
        payload = base64.urlsafe_b64encode(b"[1]").decode().rstrip("=")
        key = f"header.{payload}.signature"
        self.assertEqual(main.validate_supabase_backend_key(key), key)

    def test_numbers_must_be_finite(self) -> None:
        for value in ("nan", "inf"):
            with self.subTest(value=value), patch.dict(os.environ, {"REQUEST_TIMEOUT": value}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "REQUEST_TIMEOUT"):
                    main.get_float_env("REQUEST_TIMEOUT", default=15.0, minimum=1.0)

    def test_live_send_requires_exact_confirmation(self) -> None:
        for value in ("", "yes", "i_understand", "I UNDERSTAND"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"LIVE_SEND_CONFIRM": value}, clear=True),
            ):
                with self.assertRaisesRegex(RuntimeError, "Envio real bloqueado"):
                    main.require_live_send_confirmation()

        with patch.dict(
            os.environ,
            {"LIVE_SEND_CONFIRM": main.LIVE_SEND_CONFIRMATION},
            clear=True,
        ):
            main.require_live_send_confirmation()


class RetryTests(unittest.TestCase):
    @patch("main.time.sleep")
    @patch("main.requests.post")
    def test_retries_transient_status_then_succeeds(self, post: Mock, sleep: Mock) -> None:
        post.side_effect = [
            Mock(ok=False, status_code=429),
            Mock(ok=False, status_code=408),
            Mock(ok=True, status_code=200),
        ]

        attempts = main.send_text_message(
            instance_id="i",
            token="t",
            client_token="c",
            phone="5521999990000",
            message="oi",
            timeout=5,
            max_attempts=3,
            backoff_seconds=0.5,
        )

        self.assertEqual(attempts, 3)
        self.assertEqual(post.call_count, 3)
        # 0.5 na primeira espera, 1.0 na segunda (backoff exponencial).
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.0])

    @patch("main.time.sleep")
    @patch("main.requests.post")
    def test_does_not_retry_client_error(self, post: Mock, sleep: Mock) -> None:
        post.return_value = Mock(ok=False, status_code=400)

        with self.assertRaisesRegex(RuntimeError, "HTTP 400"):
            main.send_text_message(
                instance_id="i",
                token="t",
                client_token="c",
                phone="5521999990000",
                message="oi",
                timeout=5,
            )

        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    @patch("main.time.sleep")
    @patch("main.requests.post")
    def test_gives_up_after_max_attempts(self, post: Mock, sleep: Mock) -> None:
        post.return_value = Mock(ok=False, status_code=429)

        with self.assertRaisesRegex(RuntimeError, "após 2 tentativa"):
            main.send_text_message(
                instance_id="i",
                token="t",
                client_token="c",
                phone="5521999990000",
                message="oi",
                timeout=5,
                max_attempts=2,
                backoff_seconds=0.1,
            )

        self.assertEqual(post.call_count, 2)

    @patch("main.time.sleep")
    @patch("main.requests.post")
    def test_read_timeout_is_not_retried(self, post: Mock, sleep: Mock) -> None:
        # Timeout de leitura: a Z-API recebeu o pedido e pode ter enviado.
        # Repetir aqui é o jeito mais fácil de mandar a mensagem duas vezes.
        post.side_effect = requests.ReadTimeout()

        with self.assertRaisesRegex(RuntimeError, "resultado desconhecido"):
            main.send_text_message(
                instance_id="i",
                token="t",
                client_token="c",
                phone="5521999990000",
                message="oi",
                timeout=5,
                max_attempts=3,
                backoff_seconds=0.1,
            )

        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    @patch("main.time.sleep")
    @patch("main.requests.post")
    def test_connect_timeout_is_retried(self, post: Mock, sleep: Mock) -> None:
        # Timeout de conexão: o pedido nem chegou. Repetir é seguro.
        post.side_effect = [requests.ConnectTimeout(), Mock(ok=True, status_code=200)]

        main.send_text_message(
            instance_id="i",
            token="t",
            client_token="c",
            phone="5521999990000",
            message="oi",
            timeout=5,
            max_attempts=3,
            backoff_seconds=0.1,
        )

        self.assertEqual(post.call_count, 2)

    @patch("main.time.sleep")
    @patch("main.requests.post")
    def test_server_error_is_not_retried(self, post: Mock, sleep: Mock) -> None:
        # 504: a Z-API pode ter enviado e só a resposta se perdeu.
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                post.reset_mock()
                post.return_value = Mock(ok=False, status_code=status)

                with self.assertRaisesRegex(RuntimeError, "resultado desconhecido") as raised:
                    main.send_text_message("i", "t", "c", "5521999990000", "oi", timeout=5)

                self.assertNotIsInstance(raised.exception, main.NotSent)
                self.assertEqual(post.call_count, 1)


class FakeServices:
    """Supabase e Z-API em memória, só com o que o worker usa."""

    def __init__(self, contacts: list[tuple[str, str]], page_limit: int = 1000) -> None:
        self.contacts = [{"nome": nome, "telefone": telefone} for nome, telefone in contacts]
        self.deliveries: dict[str, dict] = {}
        self.missing_table: str | None = None
        self.page_limit = page_limit
        self.zapi: dict[str, list] = {}
        self.sent: list[str] = []

    def supabase(self, method, url, headers, params, json, timeout):
        table = url.rsplit("/", 1)[1]
        if table == self.missing_table:
            return self.response(404)
        if method == "GET":
            rows = self.contacts if table == "contacts" else list(self.deliveries.values())
            size = min(params["limit"], self.page_limit)
            return self.response(200, rows[params["offset"] : params["offset"] + size])
        if method == "POST":
            if json["phone"] in self.deliveries:
                return self.response(409)
            self.deliveries[json["phone"]] = dict(json)
            return self.response(201)
        phone = params["phone"].removeprefix("eq.")
        if method == "PATCH":
            self.deliveries[phone].update(json)
        else:
            del self.deliveries[phone]
        return self.response(204)

    def send(self, url, headers, json, timeout):
        self.sent.append(json["phone"])
        outcomes = self.zapi.get(json["phone"])
        outcome = outcomes.pop(0) if outcomes else 200
        if isinstance(outcome, Exception):
            raise outcome
        return self.response(outcome)

    @staticmethod
    def response(status, data=None):
        return Mock(ok=status < 400, status_code=status, json=Mock(return_value=data))

    def run(self, **environment) -> str:
        variables = {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_KEY": "sb_secret_example",
            "DRY_RUN": "false",
            "LIVE_SEND_CONFIRM": main.LIVE_SEND_CONFIRMATION,
            "ZAPI_INSTANCE_ID": "i",
            "ZAPI_TOKEN": "t",
            "ZAPI_CLIENT_TOKEN": "c",
            **environment,
        }
        output = io.StringIO()
        with (
            patch.dict(os.environ, variables, clear=True),
            patch("main.load_dotenv"),
            patch("main.time.sleep"),
            patch("main.requests.request", self.supabase),
            patch("main.requests.post", self.send),
            contextlib.redirect_stdout(output),
        ):
            main.main()
        return output.getvalue()


PHONES = [f"552199999000{number}" for number in range(6)]
PEOPLE = list(zip(("Ana", "Beto", "Caio", "Dora", "Eva", "Fabio"), PHONES, strict=True))


class WorkerTests(unittest.TestCase):
    def test_each_run_reaches_the_next_contacts(self) -> None:
        services = FakeServices(PEOPLE[:5])

        services.run()
        self.assertEqual(services.sent, PHONES[:3])
        services.run()
        self.assertEqual(services.sent, PHONES[:5])
        self.assertIn("Nenhum contato pendente", services.run())
        self.assertEqual(services.sent, PHONES[:5])
        self.assertEqual({row["status"] for row in services.deliveries.values()}, {"sent"})

    def test_reads_every_page_even_when_server_returns_fewer_rows(self) -> None:
        services = FakeServices(PEOPLE, page_limit=2)

        services.run()
        services.run()

        self.assertEqual(services.sent, PHONES)

    def test_dry_run_shows_only_who_would_receive_and_changes_nothing(self) -> None:
        services = FakeServices(PEOPLE[:4])
        services.deliveries[PHONES[0]] = {"phone": PHONES[0], "status": "sent"}

        output = services.run(DRY_RUN="true")

        self.assertNotIn("Ana", output)
        self.assertIn("Dora", output)
        self.assertNotIn(PHONES[1], output)
        self.assertEqual(services.sent, [])
        self.assertEqual(list(services.deliveries), PHONES[:1])

    def test_invalid_dry_run_never_reads_or_sends(self) -> None:
        services = FakeServices(PEOPLE)
        with patch.object(services, "supabase") as supabase, self.assertRaises(RuntimeError):
            services.run(DRY_RUN="treu")
        supabase.assert_not_called()
        self.assertEqual(services.sent, [])

    def test_rejected_contact_is_recorded_and_does_not_block_the_others(self) -> None:
        services = FakeServices(PEOPLE[:3])
        services.zapi[PHONES[0]] = [429, 400]

        output = services.run()

        self.assertIn("Falhou para Ana", output)
        self.assertEqual(services.deliveries[PHONES[0]], {"phone": PHONES[0], "status": "failed", "attempts": 2})
        self.assertEqual(services.deliveries[PHONES[2]]["status"], "sent")
        services.run()
        self.assertEqual(services.sent.count(PHONES[0]), 2)

    def test_unknown_result_stops_and_is_never_sent_again(self) -> None:
        for outcome in (504, requests.ReadTimeout()):
            with self.subTest(outcome=outcome):
                services = FakeServices(PEOPLE[:2])
                services.zapi[PHONES[0]] = [outcome]

                with self.assertRaisesRegex(RuntimeError, "resultado desconhecido"):
                    services.run()
                self.assertEqual(services.deliveries[PHONES[0]]["status"], "sending")

                services.run()
                self.assertEqual(services.sent, PHONES[:2])

    def test_wrong_credentials_stop_without_burning_contacts(self) -> None:
        services = FakeServices(PEOPLE[:3])
        services.zapi[PHONES[0]] = [401]

        with self.assertRaisesRegex(RuntimeError, "Confira a instância"):
            services.run()
        self.assertEqual(services.deliveries, {})

        services.run()
        self.assertEqual(services.sent, [PHONES[0], *PHONES[:3]])

    def test_contact_taken_by_another_run_is_skipped(self) -> None:
        services = FakeServices(PEOPLE[:2])
        with patch("main.fetch_handled_phones", return_value=set()):
            services.deliveries[PHONES[0]] = {"phone": PHONES[0], "status": "sending"}
            output = services.run()

        self.assertIn("outra execução já pegou: Ana", output)
        self.assertEqual(services.sent, [PHONES[1]])

    def test_missing_delivery_table_stops_before_sending(self) -> None:
        services = FakeServices(PEOPLE)
        services.missing_table = "deliveries"
        with self.assertRaisesRegex(RuntimeError, "setup.sql"):
            services.run()
        self.assertEqual(services.sent, [])

    def test_invalid_and_repeated_rows_do_not_use_up_the_limit(self) -> None:
        services = FakeServices(
            [("", PHONES[5]), ("Sem telefone", "-"), ("Ana", "+55 (21) 99999-0000"), ("Ana de novo", PHONES[0]), *PEOPLE[1:3]]
        )

        with self.assertLogs(level="WARNING") as logs:
            services.run()

        self.assertEqual(services.sent, PHONES[:3])
        self.assertNotIn(PHONES[0], "".join(logs.output))


if __name__ == "__main__":
    unittest.main()
