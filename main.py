import base64
import json
import logging
import math
import os
import time
from collections.abc import Iterator
from dataclasses import dataclass

import requests
from dotenv import load_dotenv


MESSAGE_TEMPLATE = "Olá, {nome} tudo bem com você?"
CONTACT_LIMIT_MAX = 3
DEFAULT_REQUEST_TIMEOUT = 15.0
DEFAULT_SEND_DELAY_SECONDS = 1.0
DEFAULT_DELIVERY_TABLE = "deliveries"
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_SECONDS = 0.5
PAGE_SIZE = 500
# A Z-API recusou sem processar: repetir depois da espera é seguro.
RETRYABLE_STATUS_CODES = frozenset({408, 425, 429})
# O problema é a credencial ou a instância, não este contato: tentar os outros não adianta.
CONFIGURATION_STATUS_CODES = frozenset({401, 403, 404})
TRUE_VALUES = {"1", "true", "yes", "y", "sim", "s"}
FALSE_VALUES = {"0", "false", "no", "n", "nao", "não"}
LIVE_SEND_CONFIRMATION = "I_UNDERSTAND"


@dataclass(frozen=True)
class Contact:
    nome: str
    telefone: str


class NotSent(RuntimeError):
    """A mensagem com certeza não saiu."""


class ContactRejected(NotSent):
    """A Z-API recusou este contato. Os outros podem seguir."""

    def __init__(self, message: str, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


@dataclass(frozen=True)
class Supabase:
    url: str
    key: str
    timeout: float

    def request(
        self,
        method: str,
        table: str,
        params: dict[str, str | int] | None = None,
        body: dict[str, str | int] | None = None,
        accepted: tuple[int, ...] = (),
    ) -> requests.Response:
        try:
            response = requests.request(
                method,
                f"{self.url.rstrip('/')}/rest/v1/{table}",
                headers={
                    "apikey": self.key,
                    "Authorization": f"Bearer {self.key}",
                    "Prefer": "return=minimal",
                },
                params=params,
                json=body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Falha ao acessar a tabela '{table}' no Supabase.") from exc

        if response.status_code == 404:
            raise RuntimeError(f"Tabela '{table}' não existe no Supabase. Execute o setup.sql atualizado.")
        if not response.ok and response.status_code not in accepted:
            raise RuntimeError(f"Supabase retornou HTTP {response.status_code} na tabela '{table}'.")
        return response

    def rows(self, table: str, select: str, order: str) -> Iterator[dict]:
        """Lê a tabela inteira em páginas: o Supabase corta respostas grandes."""
        offset = 0
        while True:
            params: dict[str, str | int] = {
                "select": select,
                "order": order,
                "limit": PAGE_SIZE,
                "offset": offset,
            }
            try:
                page = self.request("GET", table, params).json()
            except ValueError as exc:
                raise RuntimeError("Supabase retornou uma resposta inválida.") from exc
            if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
                raise RuntimeError("Resposta inesperada do Supabase.")
            if not page:
                return
            yield from page
            offset += len(page)


def get_required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Variável de ambiente obrigatória ausente: {name}")
    return value


def get_bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default

    normalized = value.strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise RuntimeError(
        f"Variável {name} deve usar um valor booleano explícito "
        "(true/false, 1/0, yes/no ou sim/não)."
    )


def get_jwt_role(token: str) -> str | None:
    """Lê somente o papel declarado no payload JWT, sem validar o token."""
    parts = token.split(".")
    if len(parts) != 3:
        return None

    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        decoded = base64.urlsafe_b64decode(payload.encode("ascii"))
        data = json.loads(decoded)
    except (UnicodeError, ValueError, json.JSONDecodeError):
        return None

    role = data.get("role") if isinstance(data, dict) else None
    return role if isinstance(role, str) else None


def validate_supabase_backend_key(key: str) -> str:
    """Rejeita chaves reconhecidamente destinadas a clientes públicos."""
    if key.startswith("sb_publishable_") or get_jwt_role(key) == "anon":
        raise RuntimeError(
            "SUPABASE_KEY não pode ser uma chave publishable/anon. "
            "Use uma chave secreta apenas neste worker de backend."
        )
    return key


def require_live_send_confirmation() -> None:
    confirmation = os.getenv("LIVE_SEND_CONFIRM", "")
    if confirmation != LIVE_SEND_CONFIRMATION:
        raise RuntimeError(
            "Envio real bloqueado. Defina "
            f"LIVE_SEND_CONFIRM={LIVE_SEND_CONFIRMATION} para confirmar."
        )


def get_int_env(name: str, default: int, minimum: int = 1) -> int:
    value = os.getenv(name)
    if value is None:
        return default

    try:
        parsed = int(value)
    except ValueError as exc:
        raise RuntimeError(f"Variável {name} deve ser um número inteiro.") from exc

    if parsed < minimum:
        raise RuntimeError(f"Variável {name} deve ser maior ou igual a {minimum}.")
    return parsed


def get_float_env(name: str, default: float, minimum: float = 0.0) -> float:
    value = os.getenv(name)
    if value is None:
        return default

    try:
        parsed = float(value)
    except ValueError as exc:
        raise RuntimeError(f"Variável {name} deve ser numérica.") from exc

    if not math.isfinite(parsed) or parsed < minimum:
        raise RuntimeError(f"Variável {name} deve ser maior ou igual a {minimum}.")
    return parsed


def normalize_phone(phone: str) -> str:
    return "".join(char for char in phone if char.isdigit())


def mask_phone(phone: str) -> str:
    digits = normalize_phone(phone)
    if len(digits) <= 4:
        return "*" * len(digits)
    return f"{'*' * (len(digits) - 4)}{digits[-4:]}"


def fetch_contacts(supabase: Supabase, table: str, limit: int, handled: set[str]) -> list[Contact]:
    """Os próximos `limit` contatos, por ordem de cadastro, que ainda não estão em `handled`."""
    contacts: list[Contact] = []
    used_phones: set[str] = set()

    for row in supabase.rows(table, select="nome,telefone", order="created_at.asc,id.asc"):
        nome = str(row.get("nome") or "").strip()
        telefone = normalize_phone(str(row.get("telefone") or ""))

        if not nome or not telefone:
            logging.warning("Contato ignorado por nome/telefone ausente ou inválido.")
            continue
        if telefone in handled:
            continue
        if telefone in used_phones:
            logging.warning("Contato ignorado por telefone duplicado: %s", mask_phone(telefone))
            continue

        used_phones.add(telefone)
        contacts.append(Contact(nome=nome, telefone=telefone))
        if len(contacts) >= limit:
            break

    return contacts


def build_message(contact_name: str) -> str:
    return MESSAGE_TEMPLATE.format(nome=contact_name.strip())


def unknown_result(reason: str) -> RuntimeError:
    """O pedido pode ter chegado e a mensagem pode ter saído. Repetir arrisca mandar duas vezes."""
    return RuntimeError(
        f"Envio com resultado desconhecido ({reason}): a mensagem pode ter sido entregue. "
        "Este contato não será tentado de novo. Confira no WhatsApp."
    )


def send_text_message(
    instance_id: str,
    token: str,
    client_token: str,
    phone: str,
    message: str,
    timeout: float,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
) -> int:
    """Envia uma mensagem e devolve quantas tentativas usou.

    Só repete quando é certo que a mensagem não saiu. `NotSent` também quer dizer
    isso; qualquer outro erro é resultado desconhecido.
    """
    url = f"https://api.z-api.io/instances/{instance_id}/token/{token}/send-text"
    headers = {
        "Client-Token": client_token,
        "Content-Type": "application/json",
    }
    payload = {
        "phone": phone,
        "message": message,
    }

    last_error: str = "erro desconhecido"

    for attempt in range(1, max_attempts + 1):
        is_last_attempt = attempt == max_attempts

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except requests.ConnectTimeout as exc:
            # A conexão nem abriu: o pedido não chegou à Z-API. Repetir é seguro.
            last_error = f"falha de rede ({type(exc).__name__})"
        except requests.RequestException as exc:
            raise unknown_result(type(exc).__name__) from exc
        else:
            if response.ok:
                return attempt

            last_error = f"HTTP {response.status_code}"

            if response.status_code >= 500:
                raise unknown_result(last_error)
            if response.status_code in CONFIGURATION_STATUS_CODES:
                raise NotSent(f"Z-API retornou {last_error}. Confira a instância e os tokens.")
            if response.status_code not in RETRYABLE_STATUS_CODES:
                raise ContactRejected(f"Z-API retornou {last_error}.", attempt)

        if is_last_attempt:
            break

        wait = backoff_seconds * (2 ** (attempt - 1))
        logging.warning(
            "Envio falhou (%s). Tentativa %d/%d, repetindo em %.1fs.",
            last_error,
            attempt,
            max_attempts,
            wait,
        )
        if wait > 0:
            time.sleep(wait)

    raise NotSent(f"Falha ao enviar mensagem pela Z-API após {max_attempts} tentativa(s): {last_error}.")


def fetch_handled_phones(supabase: Supabase, table: str) -> set[str]:
    """Telefones que já têm linha em `deliveries`, qualquer que seja o status."""
    return {str(row.get("phone")) for row in supabase.rows(table, select="phone", order="phone.asc")}


def reserve_delivery(supabase: Supabase, table: str, phone: str) -> bool:
    """Grava 'sending' antes do envio. A chave primária faz só um worker conseguir."""
    response = supabase.request("POST", table, body={"phone": phone, "status": "sending"}, accepted=(409,))
    return response.status_code != 409


def record_delivery(supabase: Supabase, table: str, phone: str, status: str, attempts: int) -> None:
    supabase.request("PATCH", table, {"phone": f"eq.{phone}"}, {"status": status, "attempts": attempts})


def release_delivery(supabase: Supabase, table: str, phone: str) -> None:
    supabase.request("DELETE", table, {"phone": f"eq.{phone}"})


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    load_dotenv()

    supabase_url = get_required_env("SUPABASE_URL")
    supabase_key = validate_supabase_backend_key(get_required_env("SUPABASE_KEY"))
    table_name = os.getenv("SUPABASE_TABLE", "contacts")
    dry_run = get_bool_env("DRY_RUN", default=True)
    contact_limit = min(
        get_int_env("CONTACT_LIMIT", default=CONTACT_LIMIT_MAX),
        CONTACT_LIMIT_MAX,
    )
    request_timeout = get_float_env(
        "REQUEST_TIMEOUT",
        default=DEFAULT_REQUEST_TIMEOUT,
        minimum=1.0,
    )
    send_delay = get_float_env(
        "SEND_DELAY_SECONDS",
        default=DEFAULT_SEND_DELAY_SECONDS,
        minimum=0.0,
    )
    delivery_table = os.getenv("DELIVERY_TABLE", DEFAULT_DELIVERY_TABLE)
    max_attempts = get_int_env("MAX_ATTEMPTS", default=DEFAULT_MAX_ATTEMPTS)
    backoff_seconds = get_float_env(
        "RETRY_BACKOFF_SECONDS",
        default=DEFAULT_BACKOFF_SECONDS,
        minimum=0.0,
    )

    supabase = Supabase(supabase_url, supabase_key, request_timeout)

    if dry_run:
        print("DRY_RUN ativo: nenhuma mensagem real será enviada.")
    else:
        require_live_send_confirmation()
        zapi_instance_id = get_required_env("ZAPI_INSTANCE_ID")
        zapi_token = get_required_env("ZAPI_TOKEN")
        zapi_client_token = get_required_env("ZAPI_CLIENT_TOKEN")

    handled = fetch_handled_phones(supabase, delivery_table)
    contacts = fetch_contacts(supabase, table_name, contact_limit, handled)
    if not contacts:
        print("Nenhum contato pendente.")
        return

    for contact in contacts:
        name = contact.nome
        phone = contact.telefone
        message = build_message(name)
        safe_phone = mask_phone(phone)

        if dry_run:
            print(f"[DRY_RUN] {name} ({safe_phone}): {message}")
            continue

        if not reserve_delivery(supabase, delivery_table, phone):
            print(f"Ignorado, outra execução já pegou: {name} ({safe_phone}).")
            continue

        try:
            attempts = send_text_message(
                instance_id=zapi_instance_id,
                token=zapi_token,
                client_token=zapi_client_token,
                phone=phone,
                message=message,
                timeout=request_timeout,
                max_attempts=max_attempts,
                backoff_seconds=backoff_seconds,
            )
        except ContactRejected as error:
            record_delivery(supabase, delivery_table, phone, "failed", error.attempts)
            print(f"Falhou para {name} ({safe_phone}): {error}")
        except NotSent:
            release_delivery(supabase, delivery_table, phone)
            raise
        else:
            record_delivery(supabase, delivery_table, phone, "sent", attempts)
            print(f"Mensagem enviada para {name} ({safe_phone}).")
        time.sleep(send_delay)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print(f"Erro: {error}")
        raise SystemExit(1) from error
