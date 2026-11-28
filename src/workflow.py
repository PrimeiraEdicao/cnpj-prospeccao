"""Regras de navegação e fila, independentes do Streamlit."""


def reconcile_queue(queue, available):
    """Mantém ordem e unicidade; remove apenas CNPJs indisponíveis/revisados."""
    allowed = set(available)
    return list(dict.fromkeys(n for n in queue if n in allowed))


def resolve_page(previous, old_signature, signature, pages):
    """Reinicia ao alterar filtros, mas não ao confirmar/revisar empresas."""
    if old_signature != signature:
        return 1
    return max(1, min(int(previous or 1), max(1, pages)))
