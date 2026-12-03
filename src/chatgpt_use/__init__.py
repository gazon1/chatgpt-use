"""chatgpt-use — drive your ChatGPT web subscription as a coding-agent backend."""

__version__ = "0.3.2"

#: The version of the wire contract in `docs/contract/contract.json`.
#:
#: It lives here, in the shipped package, because the JSON and the code have to
#: bump together and this is the only one of the two that is importable. The
#: test that holds them together is
#: `test_contract_coverage.py::test_the_contract_version_is_the_one_the_code_declares`.
CONTRACT_VERSION = 1
