"""#4578 pins for route-literal extraction in the doc mesh."""

import ast
import textwrap

from scripts.docs import gen_doc_mesh


def _literals(source: str) -> set[str]:
    src = textwrap.dedent(source)
    tree = ast.parse(src)
    fn = next(node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    return gen_doc_mesh._route_literals(fn, src)


def test_docstrings_decorators_and_prose_are_not_routes() -> None:
    assert _literals(
        '''
            @click.command(epilog="mentions /rpc/decorator")
            def cmd(client):
                """Mention /rpc/docstring in prose."""
                client.post("/rpc/real")
                abort("Unexpected response shape from /rpc/prose (expected object)")
            '''
    ) == {"/rpc/real"}


def test_joinedstr_children_are_not_emitted_as_route_prefixes() -> None:
    assert _literals(
        """
            def cmd(client, thing_id):
                client.get(f"/rpc/things/{thing_id}")
                raise ValueError(f"/rpc/things/{thing_id} response carried no nonce")
            """
    ) == {"/rpc/things/{thing_id}"}


def test_trailing_sentence_punctuation_is_not_part_of_a_route() -> None:
    assert _literals(
        """
            def cmd(client):
                info("calls /rpc/islands/leave.")
                client.post("/rpc/islands/leave")
            """
    ) == {"/rpc/islands/leave"}
