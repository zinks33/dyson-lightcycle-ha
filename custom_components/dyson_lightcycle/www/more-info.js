// Adds the lamp's Auto brightness and Movement switches to Home Assistant's
// normal light dialog. The light entity selects this element through its
// custom_ui_more_info attribute.
const SWITCHES = ["auto_brightness", "movement"];

const STYLE = `
  :host {
    display: flex;
    flex-direction: column;
    flex: 1;
  }
  more-info-content {
    position: relative;
    display: flex;
    flex-direction: column;
    flex: 1;
  }
  .toggles {
    box-sizing: border-box;
    width: 100%;
    max-width: 320px;
    margin: 24px auto 0;
    border-radius: 24px;
    background: var(--ha-color-fill-neutral-quiet-resting, rgba(127, 127, 127, 0.12));
    overflow: hidden;
  }
  .toggles:empty {
    display: none;
  }
  button {
    display: flex;
    align-items: center;
    gap: 16px;
    width: 100%;
    min-height: 52px;
    padding: 0 20px;
    border: 0;
    background: none;
    color: var(--primary-text-color);
    font: inherit;
    text-align: start;
    cursor: pointer;
  }
  button:focus-visible {
    outline: 2px solid var(--primary-color);
    outline-offset: -4px;
    border-radius: 24px;
  }
  button:disabled {
    opacity: 0.5;
    cursor: default;
  }
  ha-icon {
    color: var(--secondary-text-color);
  }
  button[aria-checked="true"] ha-icon {
    color: var(--state-light-active-color, var(--primary-color));
  }
  .name {
    flex: 1;
  }
  .track {
    position: relative;
    flex: none;
    width: 40px;
    height: 24px;
    border-radius: 12px;
    background: var(--disabled-color, #888);
    transition: background-color 150ms;
  }
  .track::after {
    content: "";
    position: absolute;
    top: 3px;
    inset-inline-start: 3px;
    width: 18px;
    height: 18px;
    border-radius: 50%;
    background: #fff;
    transition: inset-inline-start 150ms;
  }
  button[aria-checked="true"] .track {
    background: var(--primary-color);
  }
  button[aria-checked="true"] .track::after {
    inset-inline-start: 19px;
  }
  @media (prefers-reduced-motion: reduce) {
    .track,
    .track::after {
      transition: none;
    }
  }
`;

const ICONS = {
  auto_brightness: "mdi:brightness-auto",
  movement: "mdi:motion-sensor",
};

class DysonLightcycleMoreInfo extends HTMLElement {
  constructor() {
    super();
    this._props = {};
    this._rows = new Map();
    const root = this.attachShadow({ mode: "open" });
    const style = document.createElement("style");
    style.textContent = STYLE;
    // Home Assistant's own content element loads and shows the light controls.
    this._light = document.createElement("more-info-content");
    this._toggles = document.createElement("div");
    this._toggles.className = "toggles";
    root.append(style, this._light, this._toggles);
  }

  _set(name, value) {
    this._props[name] = value;
    if (name === "stateObj" && value) {
      // Without this attribute it shows the normal controls, not this element.
      const { custom_ui_more_info: _, ...attributes } = value.attributes;
      this._light.stateObj = { ...value, attributes };
    } else {
      this._light[name] = value;
    }
    if (name === "hass" || name === "stateObj") this._update();
  }

  _update() {
    const { hass, stateObj } = this._props;
    if (!hass || !stateObj) return;
    const deviceId = hass.entities[stateObj.entity_id]?.device_id;
    for (const key of SWITCHES) {
      const entry =
        deviceId &&
        Object.values(hass.entities).find(
          (item) =>
            item.device_id === deviceId &&
            item.platform === "dyson_lightcycle" &&
            item.translation_key === key
        );
      const state = entry && hass.states[entry.entity_id];
      let row = this._rows.get(key);
      if (!state) {
        row?.remove();
        this._rows.delete(key);
        continue;
      }
      if (!row) {
        row = this._createRow(key);
        this._rows.set(key, row);
        this._toggles.append(row);
      }
      row.entityId = entry.entity_id;
      row.disabled = !["on", "off"].includes(state.state);
      row.setAttribute("aria-checked", String(state.state === "on"));
      row.querySelector(".name").textContent =
        entry.name || state.attributes.friendly_name || key;
    }
  }

  _createRow(key) {
    const row = document.createElement("button");
    row.type = "button";
    row.setAttribute("role", "switch");
    const icon = document.createElement("ha-icon");
    icon.icon = ICONS[key];
    const name = document.createElement("span");
    name.className = "name";
    const track = document.createElement("span");
    track.className = "track";
    row.append(icon, name, track);
    row.addEventListener("click", () => {
      const on = row.getAttribute("aria-checked") === "true";
      // Home Assistant shows a message itself when the call fails.
      this._props.hass
        .callService("switch", on ? "turn_off" : "turn_on", { entity_id: row.entityId })
        .catch(() => {});
    });
    return row;
  }
}

for (const name of ["hass", "stateObj", "entry", "editMode", "data"]) {
  Object.defineProperty(DysonLightcycleMoreInfo.prototype, name, {
    get() {
      return this._props[name];
    },
    set(value) {
      this._set(name, value);
    },
  });
}

if (!customElements.get("dyson-lightcycle-more-info")) {
  customElements.define("dyson-lightcycle-more-info", DysonLightcycleMoreInfo);
}
