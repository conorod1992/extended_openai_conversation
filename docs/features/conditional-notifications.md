# Notify me when something happens

Want one alert when the washing machine finishes? [Conditional Notifications](https://github.com/conorod1992/conditional_notifications) is an **optional companion integration**. It watches for a change in Home Assistant and sends the alert. You can close the conversation or set this up entirely from its panel.

## Set up the companion

1. In HACS, open the three-dot menu and choose **Custom repositories**. Add `https://github.com/conorod1992/conditional_notifications` as an **Integration**.
2. Download **Conditional Notifications** in HACS and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration** and add **Conditional Notifications**. Open its sidebar panel.

## Get one alert at the end of the wash

First check **Developer tools → States** for an entity that reports your washer’s cycle. This example assumes `sensor.washer_cycle` changes to `finished`. Use the actual entity and state value from your installation. A power reading alone needs a different trigger.

1. Choose **Create notification** and name it **Laundry ready**.
2. Choose a **State** trigger and select the cycle entity. Enter `finished` in **To**. Leave **From** blank so the last stage can be spinning, rinsing or another state.
3. Choose **Once**. Enter **Laundry** as the title and **The washing machine has finished.** as the message. For delivery in Home Assistant, clear **Use my notification defaults** and select **Persistent notification**.
4. Review the summary and choose **Create notification**. Check **Active** before the cycle ends.

The next matching change should produce a notification in Home Assistant. If the machine is already finished, saving the watch does not create that change. Check **History** for activity and delivery results if the alert is missing.

## Repeat or cancel

**Once** stops after one accepted occurrence. Choose **Every trigger** for future cycles or **Limited count** for a set number. Each new transition into the target state can qualify, including a return from `unavailable`. Set **From** if the washer reliably reports a particular state just before finishing.

To cancel a pending or repeating watch, find it in **Active**, choose **Delete** and confirm. To keep it for later, choose **Pause** and use **Resume** under **Paused** when ready. Dismissing a delivered alert is separate from stopping a repeating watch.

## Optional voice setup

If the companion’s tools appear under **Capabilities → Function Tools → + Add → Home Assistant tool**, [add just the tools you need](../functions/home-assistant-llm-tools.md). Creating and deleting watches changes what Home Assistant will do. Review who can use the assistant before enabling those tools. After asking for an alert, check **Active** for the intended trigger, delivery and repeat settings before relying on it or asking again.
