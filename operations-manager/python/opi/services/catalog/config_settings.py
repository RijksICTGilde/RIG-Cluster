"""What a project may set on a service, and how far it may go.

Three things belong together whenever a service field becomes user-settable: a *bound* on
what is responsible, a *value* a project picks inside it, and something that checks the
choice. This module is the one shape for all three. A service declares, per field:

* the **room**: minimum, maximum (or the allowed set), and the default;
* the **layers** on which a project may set the field at all.

Those three are a platform decision, so they live in the service package and cannot be
widened from a project file. The value is user input and is judged against the
declaration -- never against a number that happens to sit in a model.

::

    service declares:     min 1,  max 100,  default 20
                                  |
    project file picks:           60          <- judged against the above
    deployment overrides:         80          <- likewise
                                  |
    connector receives:           80

Three rules follow, and they are what the code below implements:

* **One source per bound.** The model, the wizard and the error message all read the
  same declaration. A bound restated as ``le=100`` next to it is two rules that drift.
* **More specific wins.** Deployment over project, project over the service default.
  One function (``resolve_setting``), not a merge re-invented per service.
* **What a service does not declare is not settable.** Not by wizard, not by API, and
  not by hand-editing the project file either.

Three kinds of bound, and deliberately no fourth: whole numbers, Kubernetes quantities
(``100m`` and ``2`` are both CPU, ``512Mi`` and ``1Gi`` both memory, so they are parsed
and compared as numbers rather than as text), and a value out of a closed set.

A service that declares none has nothing extra checked and nothing extra settable.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Final

from opi.services.catalog.base import ConfigLayer, config_path
from opi.services.services import service_entry_config, service_entry_name
from opi.utils.k8s_quantity import K8S_QUANTITY_PATTERN, parse_k8s_cpu_to_m, parse_k8s_memory_to_mi

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from opi.services.services_enums import ServiceType


class SettingError(ValueError):
    """A value that falls outside what the service declared, or a field it did not.

    Carries the message a user reads, so every road into a project file -- wizard, API,
    hand-edited YAML -- reports the same sentence.

    ``setting`` is set when the refusal is about a VALUE, so a caller that may not repeat
    the value it read (a block whose surrounding content is free-form and may hold a
    secret) can render the same refusal from the declaration instead. It stays None for a
    refusal that names no value at all, such as a field set on a layer the service does
    not open up.
    """

    def __init__(self, message: str, *, setting: ConfigSetting | None = None) -> None:
        super().__init__(message)
        self.setting = setting


class QuantityKind(Enum):
    """Which Kubernetes quantity a bound is expressed in.

    The two are not interchangeable: ``2`` means two cores for CPU and two bytes for
    memory. Naming the kind picks the parser. Compare the parsed numbers, never the text:
    ``1Gi`` sorts before ``512Mi`` alphabetically and is four times as large.
    """

    MEMORY = "memory"
    CPU = "cpu"


#: The parser per kind. ``opi/services/resource_analyzer.py`` is where the platform turns a
#: Kubernetes quantity into a number, for auto-tune and for the storage ceiling.
_QUANTITY_PARSERS: Final[dict[QuantityKind, Callable[[str], float]]] = {
    QuantityKind.MEMORY: parse_k8s_memory_to_mi,
    QuantityKind.CPU: parse_k8s_cpu_to_m,
}

#: How a layer is named to a user, for the message that refuses a value on a layer the
#: service does not open up.
_LAYER_LABEL: Final[dict[ConfigLayer, str]] = {
    ConfigLayer.PROJECT: "op projectniveau",
    ConfigLayer.COMPONENT: "per component",
    ConfigLayer.DEPLOYMENT: "per deployment",
    ConfigLayer.DEPLOYMENT_COMPONENT: "per component binnen een deployment",
}

#: The layers from least to most specific. ``resolve_setting`` walks this backwards, so
#: this tuple IS the "more specific wins" rule; there is no second ordering anywhere.
_SPECIFICITY: Final[tuple[ConfigLayer, ...]] = (
    ConfigLayer.PROJECT,
    ConfigLayer.COMPONENT,
    ConfigLayer.DEPLOYMENT,
    ConfigLayer.DEPLOYMENT_COMPONENT,
)


class _Missing:
    """Sentinel for "this config block does not mention the field at all".

    A distinct type rather than ``None``, because ``None`` is a value a project file can
    genuinely carry and "absent" and "explicitly empty" are not the same answer.
    """

    def __repr__(self) -> str:
        return "MISSING"


#: The one instance; compare with ``is``.
MISSING: Final[_Missing] = _Missing()


@dataclass(frozen=True, kw_only=True)
class ConfigSetting(ABC):
    """One field of a service's config that a project may set, plus its room.

    ``path`` is dot-separated and relative to the service's ``config`` block, so a
    nested field is ``"resources.requests.memory"``. ``layers`` names every layer the
    field may be set on; anywhere else it is refused, which is how a field is opened up
    deliberately rather than by accident. ``default`` is what the service does when no
    layer says anything, and it is checked against the declaration's own bounds at
    import time -- a default outside its own room is a bug in the declaration, not
    something to discover in production.

    ``default=None`` declares a field that is simply NOT SET until a layer says
    something: ``resolve_setting`` then answers None and the consumer leaves the thing
    out. It is for a field whose "off" has no number to stand for it, such as an age
    limit on top of a count limit, where 0 would be a magic value in a range that starts
    at 1. A None default is not held against the bounds, because it is not a value in them.
    """

    path: str
    layers: tuple[ConfigLayer, ...]
    default: Any
    #: What the field is called on screen. Used by the form field built from this
    #: declaration, so the label is not typed a second time next to the widget.
    label: str
    #: The sentence a user reads when they try to CHANGE this field, for a field whose
    #: value is fixed once it is set. None means the field moves freely. The sentence
    #: rather than a flag, because what is behind the lock differs per field and the
    #: refusal has to say what the way forward is.
    locked: str | None = None
    #: Why the bound is where it is, for a bound whose numbers do not explain themselves.
    #: Appended to the refusal and to ``latitude()``; None leaves both as they are.
    reason: str | None = None

    def __post_init__(self) -> None:
        if not self.path:
            raise ValueError("Een instelbaar veld heeft een pad nodig")
        if not self.layers:
            raise ValueError(f"Instelbaar veld '{self.path}' noemt geen enkele laag waarop het gezet mag worden")
        if self.judges_changes and len(self.layers) > 1:
            raise ValueError(
                f"Instelbaar veld '{self.path}' beoordeelt een WIJZIGING en mag daarom op precies een laag "
                f"staan; het noemt er {len(self.layers)}. De wijzigingsregel vergelijkt per configBLOK, "
                f"terwijl de effectieve waarde uit de meest specifieke laag komt die iets zegt -- staat het "
                f"veld op twee lagen, dan is dezelfde verlaging een laag lager op te schrijven zonder dat "
                f"een blok kleiner wordt. Wie dit veld op meer dan een laag nodig heeft, moet eerst de "
                f"OPGELOSTE waarde per plek laten vergelijken."
            )
        if self.default is None:
            return
        try:
            self.check(self.default)
        except SettingError as e:
            raise ValueError(f"De standaardwaarde van '{self.path}' valt buiten zijn eigen speelruimte: {e}") from e

    @property
    def default_sentence(self) -> str:
        """What the service does when no layer says anything, as one Dutch sentence."""
        return "Standaard niet gezet." if self.default is None else f"Standaard {self.default}."

    @property
    def locked_sentence(self) -> str:
        """The lock as a trailing sentence for ``latitude()``, empty when the field moves freely."""
        return f" {self.locked}" if self.locked else ""

    @property
    def reason_sentence(self) -> str:
        """The reason behind the bound as a trailing sentence, empty when there is none."""
        return f" {self.reason}" if self.reason else ""

    @property
    def judges_changes(self) -> bool:
        """Whether this setting judges a CHANGE, i.e. overrides ``check_change``.

        Read by ``__post_init__``, because a rule about a change is only sound on a field
        that lives on exactly one layer -- see the refusal there. Giving ``check_change`` a
        body IS the answer; there is no flag to remember. A subclass whose hook only judges
        under a condition of its own (``QuantitySetting.grow_only``) narrows it down from
        here. ``locked`` is judged by the base hook, so it counts whatever the subclass is.
        """
        return self.locked is not None or type(self).check_change is not ConfigSetting.check_change

    @property
    def path_parts(self) -> tuple[str, ...]:
        """``path`` split into the keys to walk in a config block."""
        return tuple(self.path.split("."))

    def allows(self, layer: ConfigLayer) -> bool:
        """Whether a project may set this field at ``layer``."""
        return layer in self.layers

    def yaml_path(self, service: ServiceType, layer: ConfigLayer) -> str:
        """Where this field lives in the project file at ``layer``.

        Built with ``config_path`` like every other service path, so a form field made
        from this declaration writes to the same place the validation reads.

        Raises:
            SettingError: if the service does not open the field up at ``layer``.
        """
        if not self.allows(layer):
            raise SettingError(wrong_layer_message(self, layer))
        return config_path(layer, service, "config", *self.path_parts)

    @abstractmethod
    def check(self, value: Any) -> Any:  # noqa: ANN401  # a project-file value
        """Judge one value and return it (normalised where that means the same value).

        Raises:
            SettingError: with the sentence the user reads.
        """

    @abstractmethod
    def latitude(self) -> str:
        """The room, as one Dutch sentence, for a help text or an API description.

        The wizard's help text comes from here rather than being written out a second
        time, which is what keeps the screen and the validation on the same bounds.
        """

    def check_change(self, previous: Any, new: Any) -> None:  # noqa: ANN401  # a project-file value
        """Judge a value against the one it replaces. Refuses any change on a ``locked`` field.

        A setting whose field cannot move both ways overrides this, and calls up to here so
        the lock keeps holding.

        Raises:
            SettingError: if the change itself is refused, whatever the bounds say.
        """
        if self.locked and previous != new:
            raise SettingError(self.locked)


@dataclass(frozen=True, kw_only=True)
class IntegerSetting(ConfigSetting):
    """A whole number between two bounds, e.g. a connection limit or an instance count."""

    minimum: int
    maximum: int

    def __post_init__(self) -> None:
        if self.minimum > self.maximum:
            raise ValueError(f"Instelbaar veld '{self.path}': minimum {self.minimum} ligt boven maximum {self.maximum}")
        super().__post_init__()

    def check(self, value: Any) -> int:  # noqa: ANN401  # a project-file value
        # bool is an int in Python, and "true" is not a number anyone meant to write.
        if isinstance(value, bool):
            raise SettingError(f"'{self.path}' moet een geheel getal zijn; je gaf {value!r}.")
        if isinstance(value, str):
            try:
                value = int(value.strip())
            except ValueError:
                raise SettingError(f"'{self.path}' moet een geheel getal zijn; je gaf {value!r}.") from None
        if not isinstance(value, int):
            raise SettingError(f"'{self.path}' moet een geheel getal zijn; je gaf {value!r}.")
        if not self.minimum <= value <= self.maximum:
            raise SettingError(
                f"'{self.path}' moet tussen {self.minimum} en {self.maximum} liggen; je gaf {value}."
                f"{self.reason_sentence}"
            )
        return value

    def latitude(self) -> str:
        return (
            f"Een geheel getal van {self.minimum} tot en met {self.maximum}. "
            f"{self.default_sentence}{self.locked_sentence}{self.reason_sentence}"
        )


@dataclass(frozen=True, kw_only=True)
class QuantitySetting(ConfigSetting):
    """A Kubernetes quantity between two bounds: memory, CPU or a volume size.

    Compared as a number, never as text. ``grow_only`` marks a field that cannot move
    back down -- a PVC cannot shrink, so a bound of "between 1Gi and 100Gi" would let a
    reduction through that then silently does nothing or wedges the rollout. Because that
    is a rule about a change, and changes are judged per config block, a ``grow_only``
    field may name exactly one layer (enforced in ``ConfigSetting.__post_init__``).
    """

    minimum: str
    maximum: str
    kind: QuantityKind
    grow_only: bool = False

    def __post_init__(self) -> None:
        if self._parse(self.minimum) > self._parse(self.maximum):
            raise ValueError(f"Instelbaar veld '{self.path}': minimum {self.minimum} ligt boven maximum {self.maximum}")
        super().__post_init__()

    def _parse(self, value: Any) -> float:  # noqa: ANN401  # a project-file value
        """The value as a number in the kind's base unit (MiB or millicores)."""
        if not isinstance(value, str):
            raise SettingError(
                f"'{self.path}' moet een Kubernetes-hoeveelheid zijn zoals {self.minimum} of {self.maximum}; "
                f"je gaf {value!r}."
            )
        # The SHAPE first, then the number: the parsers strip and let a space between number
        # and unit through, so '1 Gi' and '1Gi\n' would pass as a valid quantity. The same
        # pattern the project schema uses.
        if not re.match(K8S_QUANTITY_PATTERN, value):
            raise SettingError(
                f"'{self.path}' is geen geldige Kubernetes-hoeveelheid: {value!r}. "
                f"Gebruik iets als {self.minimum} of {self.maximum}.",
                setting=self,
            )
        try:
            return float(_QUANTITY_PARSERS[self.kind](value))
        except ValueError:
            raise SettingError(
                f"'{self.path}' is geen geldige Kubernetes-hoeveelheid: {value!r}. "
                f"Gebruik iets als {self.minimum} of {self.maximum}."
            ) from None

    def check(self, value: Any) -> str:  # noqa: ANN401  # a project-file value
        amount = self._parse(value)
        if not self._parse(self.minimum) <= amount <= self._parse(self.maximum):
            raise SettingError(
                f"'{self.path}' moet tussen {self.minimum} en {self.maximum} liggen; je gaf {value}."
                f"{self.reason_sentence}"
            )
        return value

    @property
    def judges_changes(self) -> bool:
        return self.grow_only or self.locked is not None

    def check_change(self, previous: Any, new: Any) -> None:  # noqa: ANN401  # a project-file value
        super().check_change(previous, new)
        if not self.grow_only:
            return
        if self._parse(new) < self._parse(previous):
            raise SettingError(
                f"'{self.path}' kan alleen omhoog: de waarde staat nu op {previous} en {new} is kleiner."
            )

    def latitude(self) -> str:
        room = f"Een hoeveelheid van {self.minimum} tot en met {self.maximum}. {self.default_sentence}"
        room = f"{room} Je kunt deze waarde later alleen verhogen." if self.grow_only else room
        return f"{room}{self.locked_sentence}{self.reason_sentence}"


@dataclass(frozen=True, kw_only=True)
class ChoiceSetting(ConfigSetting):
    """A value out of a closed set, e.g. an image or a named registry.

    Not a bound but a membership: ``image`` and ``registry`` are free text today, and a
    value the cluster's admission rewrite does not accept turns into an endless
    OutOfSync loop instead of a sentence someone can read.
    """

    allowed: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.allowed:
            raise ValueError(f"Instelbaar veld '{self.path}' noemt geen enkele toegestane waarde")
        super().__post_init__()

    def check(self, value: Any) -> str:  # noqa: ANN401  # a project-file value
        if not isinstance(value, str) or value not in self.allowed:
            raise SettingError(
                f"'{self.path}' moet een van deze waarden zijn: {', '.join(self.allowed)}; je gaf {value!r}."
                f"{self.reason_sentence}"
            )
        return value

    def latitude(self) -> str:
        return (
            f"Een van: {', '.join(self.allowed)}. {self.default_sentence}{self.locked_sentence}{self.reason_sentence}"
        )


def wrong_layer_message(setting: ConfigSetting, layer: ConfigLayer) -> str:
    """The refusal for a field set on a layer the service does not open it up on."""
    allowed = " of ".join(_LAYER_LABEL[known] for known in _SPECIFICITY if known in setting.layers)
    return f"'{setting.path}' kun je niet {_LAYER_LABEL[layer]} zetten; dat kan alleen {allowed}."


def read_setting_value(config: Any, setting: ConfigSetting) -> Any:  # noqa: ANN401  # a project-file value
    """The raw value of ``setting`` in one config block, or ``MISSING``.

    Walks ``setting.path`` key by key. Anything that is not a dict on the way down means
    the field is not there -- a service whose config at a layer is a list (storage
    mounts) simply has nothing to read.
    """
    node: Any = config
    for part in setting.path_parts:
        if not isinstance(node, dict) or part not in node:
            return MISSING
        node = node[part]
    return node


def service_setting_value(entries: Any, service: ServiceType, setting: ConfigSetting) -> Any:  # noqa: ANN401  # a project-file value
    """What one ``services`` list says about ``setting`` for ``service``, or None.

    The layer is the list: a project's ``services``, or a deployment's. Reads the entry
    format-agnostically (``service_entry_name``/``service_entry_config``), so a configured
    service written as a uniform record is not read as unconfigured. None means "says
    nothing", which is exactly what ``resolve_setting`` skips.
    """
    for entry in entries or []:
        if service_entry_name(entry) == service.value:
            value = read_setting_value(service_entry_config(entry), setting)
            return None if value is MISSING else value
    return None


def resolve_setting(setting: ConfigSetting, values: Mapping[ConfigLayer, Any]) -> Any:  # noqa: ANN401  # a project-file value
    """The effective value: the most specific layer that says something, else the default.

    ``values`` maps a layer to what the project file has there; a layer that is absent,
    or holds ``None``, says nothing. Layers the service does not open up are never
    consulted, so a value smuggled onto one cannot take effect even if validation were
    somehow skipped.

    The returned value is checked, so a caller handing it to a connector is handing over
    something the service declared it can live with.
    """
    for layer in reversed(_SPECIFICITY):
        if not setting.allows(layer):
            continue
        value = values.get(layer)
        if value is not None:
            return setting.check(value)
    return setting.default


def check_settings(settings: Sequence[ConfigSetting], config: Any, layer: ConfigLayer) -> None:  # noqa: ANN401  # a project-file value
    """Judge every declared setting that ``config`` mentions, at ``layer``.

    Two refusals: a value outside the declared room, and a value on a layer the service
    does not open the field up on. Fails on the first one.

    Raises:
        SettingError: with the sentence the user reads.
    """
    for setting in settings:
        value = read_setting_value(config, setting)
        if value is MISSING:
            continue
        if not setting.allows(layer):
            # No value in this message, so it carries no ``setting`` either.
            raise SettingError(wrong_layer_message(setting, layer))
        try:
            setting.check(value)
        except SettingError as e:
            # Re-raised with the declaration attached, so a caller that may not repeat the
            # value can say the same thing from the bounds instead.
            raise SettingError(str(e), setting=setting) from None


def check_setting_changes(settings: Sequence[ConfigSetting], previous: Any, config: Any, layer: ConfigLayer) -> None:  # noqa: ANN401  # a project-file value
    """Judge what ``config`` changes about the settings, against ``previous``.

    A field a version does not mention stands on the service default, and that holds for
    BOTH versions. Judging only the fields the new one names would make the rule
    avoidable by leaving the field out: the effective value drops to the default, which
    is the very reduction the rule exists to refuse, and the empty wizard field is the
    road to it. So each side is read the same way -- the value if it is there, the
    default if it is not -- and a field neither version mentions is not a change at all.

    Only settings that declare a rule about changes (``locked``, ``grow_only``) do anything
    here, and such a setting lives on exactly one layer -- ``ConfigSetting.__post_init__`` refuses
    the declaration otherwise. That is what makes comparing per BLOCK the same thing as
    comparing the EFFECTIVE value: with one layer open, the block at this PLACE is the
    only thing ``resolve_setting`` would consult for that field, so a value that does not
    shrink here cannot shrink there. Spread the same field over two layers and that stops
    holding, because the reduction can then be written on the layer that wins.

    A place is finer-grained than a layer: where a service keeps a record per mount
    (the storage services on the deployment-component layer), each mount is its own
    place with its own effective value, and ``iter_service_config_blocks`` names the
    mount in the location for exactly that reason. Pair two mounts up as one block and
    the comparison is between unrelated values in both directions.

    Raises:
        SettingError: with the sentence the user reads.
    """
    for setting in settings:
        if not setting.allows(layer):
            continue
        old_value = read_setting_value(previous, setting)
        new_value = read_setting_value(config, setting)
        if old_value is MISSING and new_value is MISSING:
            continue  # neither version mentions the field: both stand on the default
        try:
            setting.check_change(
                setting.default if old_value is MISSING else old_value,
                setting.default if new_value is MISSING else new_value,
            )
        except SettingError as e:
            # Both values can be in this message, so it carries the declaration like
            # ``check_settings`` does.
            raise SettingError(str(e), setting=setting) from None
