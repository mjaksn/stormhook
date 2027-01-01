# Changelog

The app has the version of the stormhook inside it. What each version changed is in
[stormhook's changelog](https://github.com/mjaksn/stormhook/blob/main/CHANGELOG.md).

## 0.4.0

- A trigger on the forecast or an SPC outlook can have several conditions.
- Home Assistant shows a notification when stormhook itself is failing. The app asks for
  access to Home Assistant's own API for that, and uses it for nothing else.
- Both blueprints have a **Name** field. Import them again to have it: **Blueprints**, then
  **Re-import blueprint**.
- Every line in the log starts with its time.

Your settings work as they are. Once a trigger has more than one condition, 0.3.0 cannot
load them, so take a backup first if you may want to go back.

## 0.3.0

The first version of the app.
