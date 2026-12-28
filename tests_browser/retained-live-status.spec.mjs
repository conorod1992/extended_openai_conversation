import {expect, test} from "@playwright/test";
import {fixtureUrl, trackPageErrors, expectHarnessClean} from "./browser-helpers.mjs";

test("retained Assistant actions duplicate exactly once after repeated bindings", async ({page})=>{
  const errors=trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const panel=page.locator("extended-openai-management-panel");
  await expect(panel.locator(".agent-actions-menu")).toBeVisible();
  await panel.evaluate(async host=>{
    const module=await import("/custom_components/extended_openai_conversation_responses/frontend/agent-config-editor-base.js");
    for(let i=0;i<8;i++)module.bindConfiguration(host);
  });
  await panel.locator(".agent-actions-menu summary").click();
  await panel.locator("#duplicate-agent").click();
  await expect.poll(()=>page.evaluate(()=>browserHarness.calls.filter(c=>c.section==="configuration"&&c.action==="duplicate").length)).toBe(1);
  await expectHarnessClean(page,errors);
});

test("pending Duplicate survives a retained menu rebind", async ({page})=>{
  const errors=trackPageErrors(page);
  await page.goto(fixtureUrl("assistant/basics"));
  const panel=page.locator("extended-openai-management-panel");
  await expect(panel.locator(".agent-actions-menu")).toBeVisible();
  await panel.evaluate(host=>{
    const original=host._call.bind(host);
    host._call=async(section,action,...args)=>{
      if(section==="configuration"&&action==="duplicate"){
        host._testDuplicateCount=(host._testDuplicateCount||0)+1;
        await new Promise(resolve=>host._testReleaseDuplicate=resolve);
      }
      return original(section,action,...args);
    };
  });
  await panel.locator(".agent-actions-menu summary").click();
  await panel.locator("#duplicate-agent").click();
  await expect.poll(()=>panel.evaluate(host=>host._testDuplicateCount)).toBe(1);
  await panel.evaluate(async host=>{
    const module=await import("/custom_components/extended_openai_conversation_responses/frontend/agent-config-editor-base.js");
    const button=host.shadowRoot.querySelector("#duplicate-agent");
    button.disabled=false;
    module.bindConfiguration(host);
    button.click();
  });
  expect(await panel.evaluate(host=>host._testDuplicateCount)).toBe(1);
  await panel.evaluate(host=>host._testReleaseDuplicate());
  await expect.poll(()=>page.evaluate(()=>browserHarness.calls.filter(c=>c.section==="configuration"&&c.action==="duplicate").length)).toBe(1);
  await expectHarnessClean(page,errors);
});

for(const guest of [true,false])test(`${guest?"Guest Mode":"Quiet Hours"} natural expiry updates status and preserves draft`,async({page})=>{
  const errors=trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel=page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  // Start the short-lived period only after the clock has stopped. A slow
  // first render must not consume the 300 ms before the watcher is armed.
  await page.clock.install({time:new Date("2026-01-15T12:00:00Z")});
  await page.clock.pauseAt(new Date("2026-01-15T12:01:00Z"));
  await panel.evaluate(async(host,guest)=>{
    const original=host._hass.callWS;
    let reads=0;
    host._hass={...host._hass,callWS:async message=>{
      const result=await original(message);
      if(message.section===(guest?"guest_mode":"quiet_hours")&&message.action==="get"){
        const phase = host._testTimedPhase || (++reads === 1 ? "active" : "inactive");
        const active = phase === "active", scheduled = phase === "scheduled";
        const from = scheduled ? new Date(Date.now()+300).toISOString() : active ? new Date(Date.now()-1000).toISOString() : null;
        const until = active || scheduled ? new Date(Date.now()+300).toISOString() : null;
        if (guest) {
          result.status = {state:phase,currently_active:active,scheduled,active_from:from,active_until:until,indefinite:false};
          if (host._testTimedPhase) Object.assign(result, {revision:phase,config:{...result.config,guest_mode_enabled:active,guest_excluded_entities:["light.external"]}});
        } else {
          const externallyEdited = phase === "external";
          Object.assign(result, {active,period_ends_at:until,revision:phase,config:{
            ...result.config,enabled:active||scheduled||externallyEdited,max_volume:externallyEdited ? 0.46 : 0.62,
            start:externallyEdited ? "20:00" : "22:00",end:externallyEdited ? "06:30" : "07:00",
            wake_sound:externallyEdited ? "on" : "unchanged",
          }});
        }
      }
      return result;
    }};
    await host._navigate("capabilities",guest?"guest-mode":"quiet-hours");
    host._testTimedRevision = host._unsavedState.scopes.get(host._viewKey()).revision;
    if(guest)host._guestDraft.guest_excluded_entities=["light.keep_draft"];
    else host._quietHoursDraft.max_volume=0.37;
  },guest);
  const url = guest ? "capabilities/guest-mode" : "capabilities/quiet-hours";
  const focused = panel.locator(guest ? "#guest-start" : "#qh-start");
  await focused.focus();
  await expect(panel.locator(guest?"[data-guest-live-status]":"[data-qh-live-badge]")).toContainText("Active");
  await page.clock.fastForward(550);
  await expect(panel.locator(guest?"[data-guest-live-status]":"[data-qh-live-badge]")).toContainText("Inactive");
  await expect(focused).toBeFocused();
  expect(await panel.evaluate((host,guest)=>guest?host._guestDraft.guest_excluded_entities:host._quietHoursDraft.max_volume,guest)).toEqual(guest?["light.keep_draft"]:0.37);
  for (const phase of ["scheduled", "active", "inactive"]) {
    await panel.evaluate((host, phase)=>{host._testTimedPhase=phase;},phase);
    await page.clock.fastForward(61000);
    if (guest) {
      if (phase === "inactive") await expect(panel.locator("#guest-disable")).toHaveCount(0);
      else await expect(panel.locator("#guest-disable")).toHaveText(phase === "scheduled" ? "Cancel schedule" : "End Guest Mode");
      await expect(panel.locator("#guest-start")).toHaveValue(phase === "inactive" ? "" : /T/);
    } else {
      await expect(panel.locator("[data-qh-live-title]")).toHaveText({scheduled:"Outside Quiet Hours",active:"Quiet Hours active now",inactive:"Quiet Hours schedule disabled"}[phase]);
    }
    expect(await panel.evaluate((host, view)=>host._unsavedState.scopes.get(view).revision === host._testTimedRevision,url)).toBe(true);
    await expect(focused).toBeFocused();
  }
  await panel.evaluate((host, view)=>{
    host._unsavedState.scopes.get(view).discard();
    host._render();
  },url);
  if (guest) {
    await expect(panel.locator("#guest-controls-enabled")).not.toBeChecked();
    expect(await panel.evaluate(host=>host._guestDraft.guest_excluded_entities)).toEqual(["light.external"]);
  } else {
    await expect(panel.locator("#qh-enabled")).not.toBeChecked();
    await expect(panel.locator("#qh-volume")).toHaveValue("62");
  }
  await panel.evaluate(host=>{host._testTimedPhase="active";});
  await page.clock.fastForward(61000);
  await expect(panel.locator(guest ? "#guest-controls-enabled" : "#qh-enabled")).toBeChecked();
  expect(await panel.evaluate((host,view)=>host._unsavedState.scopes.get(view).revision,url)).toBe("active");
  if (!guest) {
    const end = panel.locator("#qh-end"), start = panel.locator("#qh-start");
    await end.focus();
    await panel.evaluate(host=>{host._testTimedPhase="external";});
    await page.clock.fastForward(61000);
    await expect(panel.locator(".qh-status small")).toContainText("20:00–06:30");
    await expect(end).toBeFocused();
    await expect(end).toHaveValue("07:00");
    await expect(start).toHaveValue("20:00");
    await expect(panel.locator("#qh-wake")).toHaveValue("on");
    await expect(panel.locator("#qh-volume")).toHaveValue("46");
    await expect(panel.locator("#qh-volume-value")).toHaveText("46%");
    await expect(panel.locator("#qh-volume")).toHaveAttribute("aria-valuetext","46%");
    await start.focus();
    await expect(end).toHaveValue("06:30");
    await expect(start).toBeFocused();
    expect(await panel.evaluate(host=>host._unsavedState.scopes.get(host._viewKey()).revision)).toBe("external");
  }
  await expectHarnessClean(page,errors);
});

test("Quiet Hours reconciles both satellite selectors in place and preserves the focused picker", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  await page.clock.install();
  await panel.evaluate(async host => {
    if (!customElements.get("ha-entity-picker")) customElements.define("ha-entity-picker", class extends HTMLElement {});
    const call = host._hass.callWS;
    host._hass = {...host._hass, callWS:async message => {
      const result = await call(message);
      if (message.section !== "quiet_hours" || message.action !== "get") return result;
      const version = host._testExternalVersion || 0;
      const id = "assist_satellite.kitchen";
      const media = "media_player.speaker_" + version, wake = "switch.chime_" + version;
      return {...result, revision:String(version), period_ends_at:new Date(Date.now()+1000).toISOString(),
        config:{...result.config, enabled:true, overrides:{[id]:{media_player_entity_id:media,wake_sound_entity_id:wake}}},
        satellites:[{satellite_entity_id:id,name:"Kitchen",media_player_entity_id:media,media_player_source:"manual",
          media_player_candidates:["media_player.detected"],wake_sound_entity_id:wake,wake_sound_source:"manual",
          wake_sound_candidates:["switch.detected"]}]};
    }};
    await host._navigate("capabilities", "quiet-hours");
  });

  const card = panel.locator('[data-qh-satellite="assist_satellite.kitchen"]');
  const speaker = card.locator('[data-kind="media_player_entity_id"]');
  const chime = card.locator('[data-kind="wake_sound_entity_id"]');
  const end = panel.locator("#qh-end");
  await expect(speaker).toHaveJSProperty("value", "media_player.speaker_0");
  await card.locator("summary").click();
  await expect(card.locator("details")).toHaveJSProperty("open",false);
  await end.focus();
  await panel.evaluate(host => {host._testExternalVersion = 1;});
  await page.clock.fastForward(1500);
  await expect(speaker).toHaveJSProperty("value", "media_player.speaker_1");
  await expect(speaker).toHaveJSProperty("includeEntities", ["media_player.detected","media_player.speaker_1"]);
  await expect(chime).toHaveJSProperty("value", "switch.chime_1");
  await expect(card.locator("[data-qh-media-summary]")).toContainText("media_player.speaker_1");
  await expect(card.locator("details")).toHaveJSProperty("open",false);
  await expect(end).toBeFocused();
  await card.locator("summary").click();
  await speaker.evaluate(node => {node.tabIndex = 0; window.originalQuietPicker = node;});
  await speaker.focus();
  await panel.evaluate(host => {host._testExternalVersion = 2;});
  await page.clock.fastForward(1500);
  await expect(chime).toHaveJSProperty("value", "switch.chime_2");
  await expect(speaker).toBeFocused();
  await expect(speaker).toHaveJSProperty("value", "media_player.speaker_1");
  await end.focus();
  await expect(speaker).toHaveJSProperty("value", "media_player.speaker_2");
  expect(await speaker.evaluate(node => node === window.originalQuietPicker)).toBe(true);
  expect(await panel.evaluate(host=>host._unsavedState.scopes.get(host._viewKey()).revision)).toBe("2");
  await expectHarnessClean(page,errors);
});

test("Overview live Guest Mode recovery clears the previous read warning without navigation", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.clock.install();
  await page.goto(fixtureUrl("overview", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  await panel.evaluate(async host => {
    const call = host._hass.callWS;
    host._testGuestStatusAvailable = false;
    host._hass = {...host._hass, callWS:async message => {
      if (message.section !== "overview" || message.action !== "detail") return call(message);
      if (message.kind === "memory") throw new Error("Memory read failed");
      if (message.kind !== "guest_mode") return call(message);
      if (!host._testGuestStatusAvailable) throw new Error("Guest Mode read failed");
      return {agent:{guest_mode:{state:"active_indefinitely", currently_active:true, has_home_assistant_restrictions:false}}};
    }};
    host._sectionCache.delete(host._sectionCacheKey("overview"));
    await host._loadSection(true);
  });
  const guestCard = panel.locator('[data-overview-section="guest-mode"]');
  const warning = panel.getByText("Guest Mode could not be loaded", {exact:false});
  await expect(guestCard).toContainText("Status unavailable");
  await expect(warning).toBeVisible();
  const memoryWarning = panel.locator(".overview-warnings").getByText("Memory could not be loaded.", {exact:true});
  await expect(memoryWarning).toBeVisible();
  const configure = guestCard.getByRole("button", {name:"Configure"});
  await configure.focus();

  await panel.evaluate(host => {host._testGuestStatusAvailable = true;});
  await page.clock.fastForward(61000);
  await expect(guestCard).toContainText("Active Indefinitely");
  await expect(guestCard).toHaveClass(/dashboard-tone-warning/);
  await expect(warning).toHaveCount(0);
  await expect(memoryWarning).toBeVisible();
  await expect(configure).toBeFocused();
  await expect(panel.getByText("Guest Mode is active without configured Home Assistant exclusions.")).toBeVisible();
  expect(await panel.evaluate(host => host._sectionCache.get(host._sectionCacheKey("overview"))
    ?.load_errors.map(issue => issue.key))).toEqual(["memory"]);
  await expectHarnessClean(page, errors);
});

test("Quiet Hours displays recovery guidance and retains an authored draft through unavailability", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview", "&bundle=1"));
  const panel = page.locator("extended-openai-management-panel");
  await expect(panel.locator(".dashboard-grid")).toBeVisible();
  await page.clock.install();
  await panel.evaluate(async host => {
    const call = host._hass.callWS;
    host._testQuietProjection = 0;
    host._hass = {...host._hass, callWS:async message => {
      if (message.section === "quiet_hours" && message.action === "update") {
        return {available:false, config:message.config, revision:"unverified"};
      }
      if (message.section !== "quiet_hours" || message.action !== "get") return call(message);
      const v = host._testQuietProjection;
      if (v % 2 === 0) return {available:false, error:"Restore the Quiet Hours storage file and restart."};
      const result = await call(message);
      return {...result, revision:String(v), period_ends_at:new Date(Date.now()+1000).toISOString(),
        config:{...result.config, start:v === 1 ? "21:00" : "23:00"}};
    }};
    await host._navigate("capabilities", "quiet-hours");
  });
  const guidance = panel.getByRole("alert").filter({hasText:"Restore the Quiet Hours storage file"});
  await expect(guidance).toBeVisible();
  await expect(panel.locator("#qh-start")).toHaveCount(0);
  expect(await panel.evaluate(host => !!host._unsavedState?.scopes.get(host._viewKey()))).toBe(false);

  const advance = async version => {
    await panel.evaluate((host, v) => {host._testQuietProjection = v;}, version);
    await page.clock.fastForward(62000);
  };
  const start = panel.locator("#qh-start");
  await advance(1);
  await expect(start).toHaveValue("21:00");
  await start.fill("20:15");
  await advance(2);
  await expect(guidance).toBeVisible();
  expect(await panel.evaluate(host => {
    const scope = host._unsavedState.scopes.get(host._viewKey());
    return [scope.revision, scope.read().start, scope.dirty()];
  })).toEqual(["1", "20:15", true]);
  await advance(3);
  await expect(start).toHaveValue("20:15");
  expect(await panel.evaluate(host => {
    const scope = host._unsavedState.scopes.get(host._viewKey());
    return [scope.revision, scope.result.revision];
  })).toEqual(["1", "3"]);
  expect(await panel.evaluate(async host => {
    const scope = host._unsavedState.scopes.get(host._viewKey());
    try { await scope.save(); }
    catch (error) { return error.mutationOutcome; }
    return "accepted";
  })).toBe("uncertain");
  await advance(4);
  await expect(guidance).toBeVisible();
  expect(await panel.evaluate(host => {
    const scope = host._unsavedState.scopes.get(host._viewKey());
    return [scope.result.revision, scope.uncertainSubmission?.start, scope.read().start];
  })).toEqual(["3", "20:15", "20:15"]);
  await expectHarnessClean(page, errors);
});

test("Broadcast pending history settles without device refresh or draft replacement",async({page})=>{
  const errors=trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel=page.locator("extended-openai-management-panel");
  await panel.locator("#broadcast-enabled").check();
  await expect(panel.locator(".broadcast-history")).toBeVisible();
  await panel.evaluate(async host=>{
    const original=host._hass.callWS;let reads=0;
    host._hass={...host._hass,callWS:async message=>{
      if(message.type?.endsWith("/broadcast")&&message.action==="snapshot")return {enabled:true,can_manage:true,catalog:{satellites:[],areas:[]},history:[{message:"Queued message",created_at:new Date().toISOString(),deliveries:{"assist_satellite.kitchen":{status:++reads===1?"waiting_idle":"delivered"}}}]};
      return original(message);
    }};
  });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect(panel.locator(".broadcast-history")).toContainText("Waiting for idle");
  await panel.locator("#broadcast-message").fill("Keep this unsent draft");
  await expect(panel.locator(".broadcast-history")).toContainText("Service completed");
  await expect(panel.locator("#broadcast-message")).toHaveValue("Keep this unsent draft");
  await expectHarnessClean(page,errors);
});


test("Broadcast keeps polling pending deliveries beyond recent history", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#broadcast-enabled").check();
  await expect(panel.locator(".broadcast-history")).toBeVisible();
  await panel.evaluate(host => {
    const original = host._hass.callWS;
    host._pendingBroadcastReads = 0;
    host._pendingBroadcastReleased = false;
    host._hass = {...host._hass, callWS: async message => {
      if (message.type?.endsWith("/broadcast") && message.action === "snapshot") {
        host._pendingBroadcastReads++;
        const item = {id: "old-pending", message: "Old pending announcement", created_at: new Date().toISOString(),
          deliveries: {"assist_satellite.kitchen": {status: "queued_busy"}}};
        return {enabled: true, can_manage: true, catalog: {satellites: [], areas: []},
          pending: host._pendingBroadcastReleased ? [] : [item],
          history: Array.from({length: 50}, (_, i) => ({id: `new-${i}`, message: `Finished ${i}`,
            created_at: new Date().toISOString(), deliveries: {"assist_satellite.hall": {status: "delivered"}}}))};
      }
      return original(message);
    }};
  });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await expect(panel.locator(".broadcast-history")).toContainText("Old pending announcement");
  await panel.locator("#broadcast-message").fill("Keep this draft");
  await expect.poll(() => panel.evaluate(host => host._pendingBroadcastReads)).toBeGreaterThanOrEqual(3);
  await panel.evaluate(host => host._pendingBroadcastReleased = true);
  await expect(panel.locator(".broadcast-history")).not.toContainText("Old pending announcement");
  const settled = await panel.evaluate(host => host._pendingBroadcastReads);
  await page.waitForTimeout(1300);
  expect(await panel.evaluate(host => host._pendingBroadcastReads)).toBe(settled);
  await expect(panel.locator("#broadcast-message")).toHaveValue("Keep this draft");
  await expectHarnessClean(page, errors);
});

test("Whole-home Broadcast omits retained specific selections", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.goto(fixtureUrl("overview"));
  const panel = page.locator("extended-openai-management-panel");
  await panel.locator("#broadcast-enabled").check();
  await panel.evaluate(host => {
    const original = host._hass.callWS;
    host._hass = {...host._hass, callWS: async message => {
      if (message.type?.endsWith("/broadcast") && message.action === "snapshot") return {
        enabled: true, can_manage: true, retry_token:"fixture-window", catalog: {satellites: [{id: "assist_satellite.hall", name: "Hall"}], areas: []},
        history: [], pending: [],
      };
      if (message.type?.endsWith("/broadcast") && message.action === "send") {
        host._sentBroadcast = message;
        return {id: "sent", targets: ["assist_satellite.hall"], deliveries: {"assist_satellite.hall": {status: "queued_idle"}}};
      }
      return original(message);
    }};
  });
  await panel.getByRole("button", {name:"Refresh Overview", exact:true}).click();
  await panel.locator('[data-broadcast-entity="assist_satellite.hall"]').check();
  await panel.locator('input[value="whole"]').check();
  await panel.locator("#broadcast-message").fill("Dinner is ready");
  await panel.locator("#broadcast-send").click();
  await expect.poll(() => panel.evaluate(host => host._sentBroadcast?.whole_home)).toBe(true);
  expect(await panel.evaluate(host => host._sentBroadcast.entity_ids)).toEqual([]);
  await panel.locator('input[value="selected"]').check();
  await expect(panel.locator('[data-broadcast-entity="assist_satellite.hall"]')).toBeChecked();
  await expectHarnessClean(page, errors);
});


for (const bundled of [false, true]) {
  for (const outcome of ["save", "discard"]) {
    test(`Bulk repair keeps later edits accessible after acknowledgement (${bundled}, ${outcome})`, async ({page}) => {
      const errors = trackPageErrors(page);
      await page.goto(`/tests_browser/fixture.html?route=capabilities/functions${bundled ? "&bundle=1" : ""}`);
      const panel = page.locator("extended-openai-management-panel");
      await expect(panel.locator("#function-add")).toBeVisible();
      await panel.evaluate(async host => {
        host.hass = {...host.hass, user:{id:"repair-owner", is_admin:true}};
        const call = host.hass.callWS.bind(host.hass);
        let repaired = false;
        let savedConfiguration = null;
        host._repairSubmissions = [];
        host.hass.callWS = async message => {
          if (message.section === "function_repair" && message.action === "save") {
            host._repairSubmissions.push(message.tools);
            if (host._repairSubmissions.length === 1) await new Promise(resolve => host._releaseRepairSave = resolve);
            repaired = true;
            const data = await call({...message, section:"configuration", action:"get"});
            savedConfiguration = {...data, valid:true, revision:`repaired-${host._repairSubmissions.length}`, function_repair:undefined,
              config:{...data.config, function_groups:[], functions:[{spec:{name:host._repairSubmissions.length > 1 ? "newer_tool" : "repaired_tool", description:"fixed", parameters:{type:"object", properties:{}}}, function:{type:"template", value_template:"done"}}]}};
            return structuredClone(savedConfiguration);
          }
          if (message.section === "configuration" && message.action === "get" && savedConfiguration)
            return structuredClone(savedConfiguration);
          const result = await call(message);
          if (message.section === "configuration" && message.action === "get" && !repaired)
            result.function_repair = {isolatable:false, tools_valid:false, validation_error:"Invalid YAML", tools:"- spec: [broken"};
          return result;
        };
        host._invalidateCleanConfiguration(host._agentId);
        host._configData = null;
        host._eocSectionCache?.clear?.();
        await host._loadSection(true);
      });
      const editor = panel.locator("#function-repair-editor");
      const first = JSON.stringify([{spec:{name:"repaired_tool",description:"A repaired template",parameters:{type:"object",properties:{}}},function:{type:"template",value_template:"done"}}], null, 2);
      const later = "- spec: [new temporarily invalid edits";
      await editor.fill(first);
      await panel.locator("#function-repair-save").click();
      await expect.poll(() => panel.evaluate(host => typeof host._releaseRepairSave)).toBe("function");
      await expect(panel.locator("#function-repair-save")).toBeDisabled();
      await editor.fill(later);
      await panel.evaluate(host => host._releaseRepairSave());
      await expect(panel.locator("#toast")).toContainText("Function Tools repaired");
      await expect(editor).toHaveValue(later);
      await panel.evaluate(host => host._navigate("guide"));
      await panel.evaluate(host => host._navigate("capabilities", "functions"));
      await expect(editor).toHaveValue(later);
      await expect(panel.locator("#function-repair-save")).toBeEnabled();
      await expect(panel.locator("#function-repair-discard")).toBeVisible();
      if (outcome === "discard") await panel.locator("#function-repair-discard").click();
      else {
        await editor.fill(first.replaceAll("repaired_tool", "newer_tool"));
        await panel.locator("#function-repair-save").click();
        await expect.poll(() => panel.evaluate(host => host._repairSubmissions.length)).toBe(2);
        expect(await panel.evaluate(host => host._repairSubmissions[1])).toBe(first.replaceAll("repaired_tool", "newer_tool"));
      }
      await expect(editor).toHaveCount(0);
      await expect(panel).toContainText(outcome === "save" ? "newer_tool" : "repaired_tool");
      await expect(panel.locator("#function-add")).toBeVisible();
      expect(await panel.evaluate(host => host._unsavedState.scopes.get("function-repair").dirty())).toBe(false);
      await expectHarnessClean(page, errors);
    });
  }
}


test("Quiet Hours gives the limit a stable name, spoken percentage and zero warning", async ({page}) => {
  const errors = trackPageErrors(page);
  await page.setViewportSize({width:320,height:780});
  const url = fixtureUrl("capabilities/quiet-hours", "&theme=dark");
  await page.goto(url);
  const panel = page.locator("extended-openai-management-panel");
  const toggle = panel.getByRole("switch", {name:"Enable daily schedule",exact:true});
  await expect(toggle).toHaveAccessibleDescription(/takes effect immediately after saving/);
  expect(await toggle.evaluate(node => node.labels.length)).toBe(1);
  const enabled = await toggle.isChecked();
  await panel.getByText("Enable daily schedule", {exact:true}).click();
  await expect(toggle).toBeChecked({checked:!enabled});
  await toggle.click();
  await expect(toggle).toBeChecked({checked:enabled});
  await toggle.press("Space");
  await expect(toggle).toBeChecked({checked:!enabled});
  await toggle.press("Space");
  await expect(toggle).toBeChecked({checked:enabled});
  const limit = panel.getByRole("slider", {name:"Starting volume limit",exact:true});
  const chime = panel.getByRole("combobox", {name:"Wake-word sound",exact:true});
  await expect(chime).toHaveAccessibleDescription(/Requires a compatible switch/);
  await limit.press("Home");
  await expect(limit).toBeFocused();
  await expect(limit).toHaveValue("0");
  await expect(limit).toHaveAttribute("aria-valuetext","0%");
  await expect(limit).toHaveAccessibleDescription(/At 0%.*inaudible.*even if you edit the limit/);
  await limit.press("ArrowRight");
  await expect(limit).toHaveValue("1");
  await expect(limit).toHaveAttribute("aria-valuetext","1%");
  await expect(limit).toHaveAccessibleDescription(/detects a later volume change/);
  await expect(limit).not.toHaveAccessibleDescription(/inaudible/);
  await expect(panel.locator("#qh-zero-volume")).toBeHidden();
  await chime.selectOption("unchanged");
  await expect(limit).toHaveValue("1");
  await panel.getByRole("button", {name:"Save Quiet Hours",exact:true}).click();
  await expect(panel.locator(".save-bar")).toHaveCount(0);
  // Re-enter via the fixture. The panel replaces the URL with HA's native path.
  await page.goto(url);
  await expect(limit).toHaveValue("1");
  await expect(limit).toHaveAttribute("aria-valuetext","1%");
  await expect(chime).toHaveValue("unchanged");
  expect(await page.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)).toBeLessThan(2);
  await expectHarnessClean(page, errors);
});
