/* Home Assistant custom-card public API and no-screenshot rendering contract. */

import { readFile } from "node:fs/promises";
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  AbbWelcomeIntercomCard,
  CARD_TAG,
  entitySuggestion,
} from "../../custom_components/abb_welcome/frontend/abb-welcome-intercom-card.js";

test("grid options omit rows when height is automatic", () => {
  const card = new AbbWelcomeIntercomCard();
  assert.deepEqual(card.getGridOptions(), { columns: 12, min_columns: 6 });
});

test("built-in editor exposes the supported configuration fields", () => {
  const form = AbbWelcomeIntercomCard.getConfigForm();
  assert.deepEqual(form.schema.map(({ name }) => name), [
    "camera",
    "name",
    "unlock_button",
    "ring_sensor",
    "station_id",
  ]);
  assert.equal(form.schema[0].required, true);
  assert.deepEqual(form.schema[0].selector, {
    entity: { domain: "camera" },
  });
});

test("entity suggestion follows the required { config } shape", () => {
  const hass = {
    states: {
      "camera.door": { attributes: { station_id: "door" } },
      "button.unlock": { attributes: { station_id: "door" } },
    },
    entities: {
      "camera.door": { device_id: "dev", platform: "abb_welcome" },
      "button.unlock": { device_id: "dev", platform: "abb_welcome" },
      "binary_sensor.ring": { device_id: "dev", platform: "abb_welcome" },
    },
  };
  assert.deepEqual(entitySuggestion(hass, "camera.door"), {
    config: {
      type: `custom:${CARD_TAG}`,
      camera: "camera.door",
      unlock_button: "button.unlock",
      ring_sensor: "binary_sensor.ring",
    },
  });
  assert.equal(entitySuggestion(hass, "light.nope"), null);
});

test("the card source has no snapshot/poster or private HA camera element", async () => {
  const source = await readFile(
    new URL(
      "../../custom_components/abb_welcome/frontend/abb-welcome-intercom-card.js",
      import.meta.url
    ),
    "utf8"
  );
  assert.doesNotMatch(source, /ha-camera-stream|ha-web-rtc-player/);
  assert.doesNotMatch(source, /<img\b|\bposter\s*=/);
  assert.match(source, /document\.createElement\("video"\)/);
});
