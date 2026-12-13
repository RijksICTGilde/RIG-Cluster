"""Tests for opi.utils.env_vars module."""

import pytest
from opi.utils.env_vars import (
    _detect_env_var_format,
    detect_circular_references,
    extract_variable_references,
    substitute_variables,
    validate_and_parse_env_vars,
)
from opi.utils.yaml_util import load_yaml_from_string
from ruamel.yaml.comments import CommentedMap


class TestDetectEnvVarFormat:
    """Tests for _detect_env_var_format."""

    def test_keyvalue_format(self):
        text = "DATABASE_URL=postgresql://localhost\nAPI_KEY=secret"
        assert _detect_env_var_format(text) == "keyvalue"

    def test_yaml_format(self):
        text = "database_url: postgresql://localhost\napi_key: secret"
        assert _detect_env_var_format(text) == "yaml"

    def test_yaml_with_document_start(self):
        text = "---\nkey: value"
        assert _detect_env_var_format(text) == "yaml"

    def test_mixed_more_keyvalue(self):
        text = "A=1\nB=2\nc: 3"
        assert _detect_env_var_format(text) == "keyvalue"

    def test_mixed_more_yaml(self):
        text = "a: 1\nb: 2\nC=3"
        assert _detect_env_var_format(text) == "yaml"

    def test_skips_empty_lines(self):
        text = "\n\nDATABASE_URL=value\n\n"
        assert _detect_env_var_format(text) == "keyvalue"

    def test_skips_comments(self):
        text = "# comment\nDATABASE_URL=value"
        assert _detect_env_var_format(text) == "keyvalue"

    def test_only_comments_and_blanks(self):
        text = "# comment\n\n# another"
        assert _detect_env_var_format(text) == "keyvalue"

    def test_lowercase_keyvalue_not_misdetected_as_yaml(self):
        """Lowercase key=value lines should count as keyvalue, not fall through to yaml."""
        text = "my_var=hello\nother_key: world"
        assert _detect_env_var_format(text) == "keyvalue", "lowercase key=value should count as keyvalue indicator"

    def test_yaml_with_curly_brace_start(self):
        text = "{\nkey: value\n}"
        assert _detect_env_var_format(text) == "yaml"

    def test_yaml_with_bracket_start(self):
        text = "[\nvalue1\n]"
        assert _detect_env_var_format(text) == "yaml"

    def test_yaml_with_equals_in_quoted_value(self):
        """YAML lines whose value contains '=' (e.g. URL query strings) are still YAML."""
        text = 'DATABASE_URL: "postgresql://host/db?schema=public"'
        assert _detect_env_var_format(text) == "yaml"

    def test_yaml_multiple_lines_with_equals_in_values(self):
        """Multiple YAML lines with '=' in their quoted values must be detected as YAML."""
        text = 'DATABASE_URL: "postgresql://$U:$P@$H/$D?schema=$S"\nNEXTAUTH_URL: "https://$PUBLIC_HOST"\n'
        assert _detect_env_var_format(text) == "yaml"

    def test_keyvalue_not_confused_by_colon_in_value(self):
        """KEY=VALUE lines with ':' in the value remain keyvalue."""
        text = "DATABASE_URL=postgresql://host:5432/db"
        assert _detect_env_var_format(text) == "keyvalue"


class TestValidateAndParseEnvVars:
    """Tests for validate_and_parse_env_vars."""

    # None/empty inputs
    def test_none_input(self):
        assert validate_and_parse_env_vars(None) == {}

    def test_empty_string(self):
        assert validate_and_parse_env_vars("") == {}

    # KEY=VALUE format
    def test_basic_keyvalue(self):
        result = validate_and_parse_env_vars("DATABASE_URL=postgresql://localhost")
        assert result == {"DATABASE_URL": "postgresql://localhost"}

    def test_multiple_keyvalue(self):
        text = "KEY1=value1\nKEY2=value2"
        result = validate_and_parse_env_vars(text)
        assert result == {"KEY1": "value1", "KEY2": "value2"}

    def test_keyvalue_with_double_quotes(self):
        result = validate_and_parse_env_vars('MY_VAR="hello world"')
        assert result == {"MY_VAR": "hello world"}

    def test_keyvalue_with_single_quotes(self):
        result = validate_and_parse_env_vars("MY_VAR='hello world'")
        assert result == {"MY_VAR": "hello world"}

    def test_keyvalue_with_equals_in_value(self):
        result = validate_and_parse_env_vars("CONNECTION=host=db;port=5432")
        assert result == {"CONNECTION": "host=db;port=5432"}

    def test_keyvalue_with_comments(self):
        text = "# This is a comment\nKEY=value\n# Another comment"
        result = validate_and_parse_env_vars(text)
        assert result == {"KEY": "value"}

    def test_keyvalue_empty_value(self):
        result = validate_and_parse_env_vars("EMPTY_VAR=")
        assert result == {"EMPTY_VAR": ""}

    def test_keyvalue_quoted_empty_double(self):
        result = validate_and_parse_env_vars('EMPTY_VAR=""')
        assert result == {"EMPTY_VAR": ""}

    def test_keyvalue_quoted_empty_single(self):
        result = validate_and_parse_env_vars("EMPTY_VAR=''")
        assert result == {"EMPTY_VAR": ""}

    def test_keyvalue_skips_blank_lines(self):
        text = "\nKEY=value\n\n"
        result = validate_and_parse_env_vars(text)
        assert result == {"KEY": "value"}

    # YAML format
    def test_yaml_basic(self):
        text = "database_url: postgresql://localhost\napi_key: secret"
        result = validate_and_parse_env_vars(text)
        assert result == {"database_url": "postgresql://localhost", "api_key": "secret"}

    def test_yaml_with_numbers(self):
        text = "PORT: 8080\nREPLICAS: 3"
        result = validate_and_parse_env_vars(text)
        assert result == {"PORT": "8080", "REPLICAS": "3"}

    def test_yaml_with_booleans(self):
        text = "DEBUG: true\nVERBOSE: false"
        result = validate_and_parse_env_vars(text)
        assert result == {"DEBUG": "true", "VERBOSE": "false"}

    def test_yaml_with_the_word_null_as_value(self):
        text = "OPTIONAL_VAR: null"
        result = validate_and_parse_env_vars(text)
        assert result == {"OPTIONAL_VAR": "null"}

    def test_yaml_with_none_no_value(self):
        # "OPTIONAL_VAR:" alone is not detected as YAML (regex requires value after colon),
        # so we need additional YAML context to trigger YAML parsing
        text = "---\nOPTIONAL_VAR:"
        result = validate_and_parse_env_vars(text)
        assert result == {"OPTIONAL_VAR": ""}

    # Error cases
    def test_invalid_format_no_equals(self):
        with pytest.raises(ValueError, match="Invalid format"):
            validate_and_parse_env_vars("INVALID_LINE")

    def test_empty_key(self):
        with pytest.raises(ValueError, match="key cannot be empty"):
            validate_and_parse_env_vars("=value")

    def test_invalid_key_format(self):
        with pytest.raises(ValueError, match="Invalid key format"):
            validate_and_parse_env_vars("123BAD=value")

    def test_invalid_key_with_spaces(self):
        with pytest.raises(ValueError, match="Invalid key format"):
            validate_and_parse_env_vars("BAD KEY=value")

    # Regression: alias-editor reproducer
    def test_yaml_aliases_with_equals_in_quoted_values(self):
        """Regression for alias-editor bug: YAML lines whose quoted value
        contains '=' must be parsed as YAML, not split as KEY=VALUE."""
        text = (
            'DATABASE_URL: "postgresql://$U:$P@$H:$PORT/$D?schema=$S"\n'
            'DATABASE_DIRECT_URL: "postgresql://$U:$P@$H:$PORT/$D?schema=$S"\n'
            'NEXTAUTH_URL: "https://$PUBLIC_HOST"\n'
        )
        result = validate_and_parse_env_vars(text)
        assert result == {
            "DATABASE_URL": "postgresql://$U:$P@$H:$PORT/$D?schema=$S",
            "DATABASE_DIRECT_URL": "postgresql://$U:$P@$H:$PORT/$D?schema=$S",
            "NEXTAUTH_URL": "https://$PUBLIC_HOST",
        }

    # JSON is a subset of YAML, so it parses as YAML once detected
    def test_multiline_json(self):
        text = '{\n  "API_KEY": "secret",\n  "PORT": 8080\n}'
        assert validate_and_parse_env_vars(text) == {"API_KEY": "secret", "PORT": "8080"}

    def test_single_line_json_is_rejected(self):
        """Detection only sees YAML when the text starts with "{\\n"."""
        with pytest.raises(ValueError, match="Invalid format"):
            validate_and_parse_env_vars('{"API_KEY": "secret"}')

    def test_yaml_block_scalar(self):
        text = "CERT: |\n  line one\n  line two"
        assert validate_and_parse_env_vars(text) == {"CERT": "line one\nline two"}

    @pytest.mark.parametrize(
        "text",
        [
            "CONFIG:\n  NESTED: value",
            "HOSTS:\n  - a\n  - b",
            '{\n  "CONFIG": {"NESTED": "value"}\n}',
        ],
        ids=["yaml-map", "yaml-list", "json-object"],
    )
    def test_nested_value_is_rejected(self, text):
        with pytest.raises(ValueError, match="unsupported value type"):
            validate_and_parse_env_vars(text)

    # CommentedMap input
    def test_commented_map_input(self):
        cm = CommentedMap()
        cm["KEY1"] = "value1"
        cm["KEY2"] = "value2"
        result = validate_and_parse_env_vars(cm)
        assert result == {"KEY1": "value1", "KEY2": "value2"}
        assert isinstance(result, dict)
        assert not isinstance(result, CommentedMap)

    def test_commented_map_with_invalid_key_is_rejected(self):
        """Regression: the mapping form went through unchecked (RC-327 stap 3)."""
        cm = CommentedMap()
        cm["MY KEY"] = "value1"
        with pytest.raises(ValueError, match="Invalid key format"):
            validate_and_parse_env_vars(cm)


#: Every value shape that YAML 1.2 would otherwise resolve to something else, as written.
AS_WRITTEN_VALUES = [
    "0123",
    "010",
    "007",
    "0o17",
    "0x1F",
    "1.10",
    "1e3",
    "1_000",
    ".inf",
    "true",
    "True",
    "~",
    "null",
    "2026-01-01",
    "yes",
    "on",
]


class TestYamlEnvVarValuesStayAsWritten:
    """A value in YAML text reaches the container as the text the author typed."""

    @pytest.mark.parametrize("value", AS_WRITTEN_VALUES)
    def test_an_unquoted_value_stays_as_written(self, value):
        assert validate_and_parse_env_vars(f"A: {value}") == {"A": value}

    @pytest.mark.parametrize("value", AS_WRITTEN_VALUES)
    def test_both_input_shapes_give_the_same_value(self, value):
        assert validate_and_parse_env_vars(f"A: {value}\nB: x") == validate_and_parse_env_vars(f"A={value}\nB=x")

    @pytest.mark.parametrize("text", ["A: '0123'", 'A: "0123"'])
    def test_a_quoted_value_loses_its_quotes(self, text):
        assert validate_and_parse_env_vars(text) == {"A": "0123"}

    def test_an_empty_value_is_an_empty_string(self):
        assert validate_and_parse_env_vars("A:") == {"A": ""}

    @pytest.mark.parametrize("text", ["A:\n  B: 1", "A:\n  - one"])
    def test_a_mapping_or_a_list_as_a_value_is_rejected(self, text):
        with pytest.raises(ValueError, match="unsupported value type"):
            validate_and_parse_env_vars(text)

    def test_the_rejection_does_not_name_the_value(self):
        with pytest.raises(ValueError, match="unsupported value type") as excinfo:
            validate_and_parse_env_vars("A:\n  B: secret")
        assert "secret" not in str(excinfo.value)


class TestLegacyMappingValuesKeepTheirParsedForm:
    """A hand-written ``user-env-vars`` mapping in a project file is read by the
    project-file loader, so an unquoted number there still needs quoting."""

    def test_a_number_in_a_mapping_arrives_as_a_number(self):
        mapping = load_yaml_from_string("A: 010\nB: '010'\n")
        assert validate_and_parse_env_vars(mapping) == {"A": 10, "B": "010"}


class TestExtractVariableReferences:
    """Tests for extract_variable_references."""

    def test_dollar_var_syntax(self):
        result = extract_variable_references("$HOST:$PORT")
        assert result == ["HOST", "PORT"]

    def test_braced_var_syntax(self):
        result = extract_variable_references("${USER}@${HOST}")
        assert result == ["HOST", "USER"]

    def test_mixed_syntax(self):
        result = extract_variable_references("$VAR1 and ${VAR2}")
        assert result == ["VAR1", "VAR2"]

    def test_empty_string(self):
        assert extract_variable_references("") == []

    def test_none_input(self):
        assert extract_variable_references(None) == []

    def test_no_variables(self):
        assert extract_variable_references("plain text") == []

    def test_duplicate_references(self):
        result = extract_variable_references("$VAR and $VAR again")
        assert result == ["VAR"]

    def test_result_is_sorted(self):
        result = extract_variable_references("$ZEBRA $ALPHA $MIDDLE")
        assert result == ["ALPHA", "MIDDLE", "ZEBRA"]

    def test_underscore_in_name(self):
        result = extract_variable_references("$MY_VAR_NAME")
        assert result == ["MY_VAR_NAME"]

    def test_var_with_numbers(self):
        result = extract_variable_references("$VAR1 ${VAR2}")
        assert result == ["VAR1", "VAR2"]


class TestSubstituteVariables:
    """Tests for substitute_variables."""

    def test_simple_dollar_substitution(self):
        result = substitute_variables("$HOST:$PORT", {"HOST": "localhost", "PORT": "5432"})
        assert result == "localhost:5432"

    def test_braced_substitution(self):
        result = substitute_variables("${USER}@${HOST}", {"USER": "admin", "HOST": "db.svc"})
        assert result == "admin@db.svc"

    def test_escaped_dollar(self):
        result = substitute_variables("Price: $$10", {})
        assert result == "Price: $10"

    def test_escaped_dollar_with_vars(self):
        result = substitute_variables("$$literal and $VAR", {"VAR": "value"})
        assert result == "$literal and value"

    def test_missing_variable_raises(self):
        with pytest.raises(ValueError, match="not found in context"):
            substitute_variables("$MISSING", {"OTHER": "value"})

    def test_empty_template(self):
        result = substitute_variables("", {"VAR": "value"})
        assert result == ""

    def test_none_template(self):
        result = substitute_variables(None, {"VAR": "value"})
        assert result is None

    def test_no_variables_in_template(self):
        result = substitute_variables("plain text", {})
        assert result == "plain text"

    def test_mixed_syntax_substitution(self):
        result = substitute_variables(
            "$A and ${B}",
            {"A": "first", "B": "second"},
        )
        assert result == "first and second"

    def test_value_with_backslash_digit(self):
        """Values containing backslash-digit (e.g. \\1) must not crash re.sub."""
        result = substitute_variables("$CONN", {"CONN": r"jdbc:host?opt=\1"})
        assert result == r"jdbc:host?opt=\1"


class TestDetectCircularReferences:
    """Tests for detect_circular_references."""

    def test_no_cycle(self):
        aliases = {"A": "$B", "B": "literal_value"}
        detect_circular_references(aliases)  # should not raise

    def test_simple_cycle(self):
        aliases = {"A": "$B", "B": "$A"}
        with pytest.raises(ValueError, match="Circular reference detected"):
            detect_circular_references(aliases)

    def test_longer_cycle(self):
        aliases = {"A": "$B", "B": "$C", "C": "$A"}
        with pytest.raises(ValueError, match="Circular reference detected"):
            detect_circular_references(aliases)

    def test_empty_input(self):
        detect_circular_references({})  # should not raise

    def test_no_dependencies_on_other_aliases(self):
        aliases = {"A": "$EXTERNAL", "B": "literal"}
        detect_circular_references(aliases)  # should not raise

    def test_self_referencing(self):
        aliases = {"A": "$A"}
        with pytest.raises(ValueError, match="Circular reference detected"):
            detect_circular_references(aliases)

    def test_chain_without_cycle(self):
        aliases = {"A": "$B", "B": "$C", "C": "final"}
        detect_circular_references(aliases)  # should not raise

    def test_cycle_message_contains_path(self):
        aliases = {"X": "$Y", "Y": "$Z", "Z": "$X"}
        with pytest.raises(ValueError, match=r"X.*Y.*Z.*X|Y.*Z.*X.*Y|Z.*X.*Y.*Z"):
            detect_circular_references(aliases)
