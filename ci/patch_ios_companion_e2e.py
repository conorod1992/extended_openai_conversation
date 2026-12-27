#!/usr/bin/env python3
"""Patch a pinned Home Assistant iOS E2E test to exercise EOAI in-app."""

from __future__ import annotations

import argparse
from pathlib import Path

CALLS = """        grantNotificationPermission()
        openNativeSettingsFromFrontend()
"""

REPLACEMENT_CALLS = """        grantNotificationPermission()
        openExtendedOpenAIAndEditAgent()
        verifyExtendedOpenAIAfterBackgroundResume()
"""

MARKER = """    // MARK: - Helpers
"""

HELPERS = r'''
    private var eoaiName: XCUIElement {
        app.webViews.firstMatch.textFields
            .matching(NSPredicate(format: "label BEGINSWITH[c] %@", "Assistant name"))
            .firstMatch
    }

    private func openEOAIGeneral() {
        let webView = app.webViews.firstMatch
        wait(for: webView, timeout: Timeout.frontend, "HA frontend WebView")
        let navigate = webView.descendants(matching: .any)
            .matching(NSPredicate(format: "label BEGINSWITH[c] %@", "Navigate"))
            .firstMatch
        // Cold launch can restore the precise route, EOAI Overview or HA's
        // dashboard. Only open the drawer when the EOAI toolbar is absent.
        if !navigate.waitForExistence(timeout: Timeout.optional) && !eoaiName.exists {
            let extendedOpenAI = webElement(labelContaining: "extended openai")
            tapEOAIElement(
                webElement(labelContaining: "sidebar toggle"),
                until: extendedOpenAI,
                "frontend sidebar",
                requireHittable: false
            )

            var sidebarScrolls = 0
            while !extendedOpenAI.isHittable, sidebarScrolls < 6 {
                webView.swipeUp()
                sidebarScrolls += 1
            }
            XCTAssertTrue(extendedOpenAI.isHittable, "Extended OpenAI sidebar entry stayed off-screen")
            tapEOAIElement(extendedOpenAI, until: navigate, "Extended OpenAI navigation")
        }
        if !eoaiName.exists {
            // The Assistant group heading and the editing scope aren't links.
            let general = webView.links
                .matching(NSPredicate(format: "label ==[c] %@", "General"))
                .firstMatch
            tapEOAIElement(navigate, until: general, "EOAI destinations")
            tapEOAIElement(general, until: eoaiName, "EOAI General")
        }
        wait(for: eoaiName, timeout: Timeout.frontend, "EOAI Assistant name field")
    }

    private func captureEOAI(_ label: String) {
        let screen = XCTAttachment(screenshot: app.screenshot())
        screen.name = label
        screen.lifetime = .keepAlways
        add(screen)
    }

    private func visitOtherAssistant(returningTo title: String) {
        let webView = app.webViews.firstMatch
        let picker = webElement(labelContaining: "editing assistant")
        for name in ["Visiting assistant", title] {
            let option = webView.buttons
                .matching(NSPredicate(format: "label BEGINSWITH[c] %@", name))
                .firstMatch
            // Both names appear in the picker. Require the exact new value
            // in the editable field before accepting either switch.
            let field = webView.textFields
                .matching(NSPredicate(
                    format: "label BEGINSWITH[c] %@ AND value == %@",
                    "Assistant name", name
                ))
                .firstMatch
            tapEOAIElement(picker, until: option, "EOAI assistant picker")
            tapEOAIElement(option, until: field, "EOAI assistant switch", requireHittable: false)
        }
    }

    private func openExtendedOpenAIAndEditAgent() {
        openEOAIGeneral()
        captureEOAI("EOAI General")
        dismissLateNotificationPrompts()
        let nameField = eoaiName
        XCTAssertEqual(nameField.value as? String, "Companion acceptance assistant")
        visitOtherAssistant(returningTo: "Companion acceptance assistant")

        // The system permission alert can arrive after the in-app request
        // sheet disappears. Its dismissal steals focus from the web field.
        // Handle that specific alert, then establish keyboard focus again.
        var focusAttempts = 0
        repeat {
            nameField.tap()
            dismissLateNotificationAlert()
            focusAttempts += 1
        } while !app.keyboards.firstMatch.waitForExistence(timeout: Timeout.optional) && focusAttempts < 3
        guard app.keyboards.firstMatch.exists else {
            XCTFail("Keyboard never came up for the EOAI Assistant name")
            return
        }
        // This simulator's command-A moves the caret to the beginning without
        // selecting the WebKit value. Tap beyond the fixture's visible text,
        // then delete the actual existing characters through the native input.
        let existingName = nameField.value as? String ?? ""
        nameField.coordinate(withNormalizedOffset: CGVector(dx: 0.95, dy: 0.5)).tap()
        nameField.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: existingName.count))
        guard nameField.value as? String == "" else {
            XCTFail("EOAI Assistant name was not cleared: \(String(describing: nameField.value))")
            return
        }
        nameField.typeText("Companion app iOS saved title")
        guard nameField.value as? String == "Companion app iOS saved title" else {
            XCTFail("EOAI Assistant name did not match before Save: \(String(describing: nameField.value))")
            return
        }

        // WebKit can report a covered Save button as hittable while the software
        // keyboard is up. Use the keyboard accessory's Done control first.
        let keyboardDone = app.buttons
            .matching(NSPredicate(format: "label == %@", "Done"))
            .firstMatch
        wait(for: keyboardDone, timeout: Timeout.screen, "keyboard Done button")
        keyboardDone.tap()
        XCTAssertTrue(
            app.keyboards.firstMatch.waitForNonExistence(timeout: Timeout.screen),
            "Keyboard stayed on screen before saving the EOAI assistant"
        )

        // The review shortcut scrolls to the in-flow footer. Only the second
        // button commits, so never retry its tap on an ambiguous response.
        let review = webElement(labelContaining: "review changes")
        wait(for: review, timeout: Timeout.frontend, "EOAI review shortcut")
        review.tap()
        let save = webElement(labelContaining: "save changes")
        tapWebElement(labelContaining: "save changes", timeout: Timeout.frontend, "EOAI Save changes")
        XCTAssertTrue(save.waitForNonExistence(timeout: Timeout.frontend), "EOAI save did not settle")
        verifyEOAITitle("after saving")
        captureEOAI("EOAI saved")
    }

    private func verifyEOAITitle(_ stage: String) {
        let saved = app.webViews.firstMatch.textFields
            .matching(NSPredicate(
                format: "label BEGINSWITH[c] %@ AND value == %@",
                "Assistant name", "Companion app iOS saved title"
            ))
            .firstMatch
        wait(for: saved, timeout: Timeout.frontend, "EOAI saved Assistant name \(stage)")
    }

    private func tapEOAIElement(
        _ element: XCUIElement, until target: XCUIElement, _ description: String,
        requireHittable: Bool = true
    ) {
        let deadline = Date().addingTimeInterval(Timeout.frontend)
        repeat {
            dismissLateNotificationPrompts()
            if target.exists && (!requireHittable || target.isHittable) { return }
            if element.exists && element.isHittable { element.tap() }
            if requireHittable {
                if isHittable(target, within: Timeout.optional) { return }
            } else if target.waitForExistence(timeout: Timeout.optional) { return }
        } while Date() < deadline
        XCTFail("The \(description) did not open after handling notification prompts")
    }

    @discardableResult
    private func dismissLateNotificationPrompts(waitForAlert: TimeInterval = 0) -> Bool {
        let request = app.buttons[.notificationPermissionRequestPrimary]
        if request.exists {
            grantNotificationPermission()
            return true
        }
        let alert = springboard.alerts
            .matching(NSPredicate(format: "label CONTAINS[c] %@", "Would Like to Send You Notifications"))
            .firstMatch
        guard alert.waitForExistence(timeout: waitForAlert) else { return false }
        let allow = alert.buttons["Allow"]
        wait(for: allow, timeout: Timeout.screen, "notification permission Allow button")
        allow.tap()
        XCTAssertTrue(
            alert.waitForNonExistence(timeout: Timeout.screen),
            "Notification permission alert stayed on screen"
        )
        return true
    }

    private func dismissLateNotificationAlert() {
        guard dismissLateNotificationPrompts(waitForAlert: Timeout.optional) else { return }
        // The permission sheet may have consumed the original field tap.
        eoaiName.tap()
    }

    private func verifyExtendedOpenAIAfterBackgroundResume() {
        XCUIDevice.shared.press(.home)
        app.activate()
        verifyEOAITitle("after returning from the background")
        app.terminate()
        app.launch()
        openEOAIGeneral()
        verifyEOAITitle("after relaunch")
        captureEOAI("EOAI relaunched")
        visitOtherAssistant(returningTo: "Companion app iOS saved title")
    }

'''

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout", type=Path)
    args = parser.parse_args()

    target = args.checkout / "Tests/UI/OnboardingE2ETests.swift"
    text = target.read_text(encoding="utf-8")

    if CALLS not in text:
        raise SystemExit("Pinned iOS E2E source no longer has the expected onboarding call sequence")
    if MARKER not in text:
        raise SystemExit("Pinned iOS E2E source no longer has the expected helper marker")

    text = text.replace(CALLS, REPLACEMENT_CALLS, 1)
    text = text.replace(MARKER, HELPERS + MARKER, 1)
    target.write_text(text, encoding="utf-8")

    testing_lane = args.checkout / "fastlane/lanes/testing.rb"
    lane_text = testing_lane.read_text(encoding="utf-8")
    earlier_lanes, lane_marker, e2e_lane = lane_text.partition("lane :e2e do |options|")
    if not lane_marker:
        raise SystemExit("Pinned iOS Fastlane source no longer has the expected E2E lane")
    e2e_anchor = "xcargs: 'COMPILER_INDEX_STORE_ENABLE=NO',"
    # The pinned Fastlane predates its collect_test_diagnostics option. xcargs
    # forwards the supported Xcode flag without requiring a Gemfile update.
    e2e_replacement = """xcargs: 'COMPILER_INDEX_STORE_ENABLE=NO -collect-test-diagnostics never',
    derived_data_path: File.join(ENV.fetch('IOS_DIR'), 'eoai-native'),
    xctestrun: Dir[File.join(ENV.fetch('IOS_DIR'), 'eoai-native/Build/Products/*.xctestrun')].fetch(0),
    test_without_building: true,"""
    if e2e_anchor not in e2e_lane:
        raise SystemExit("Pinned iOS E2E Fastlane lane no longer has the expected run_tests options")
    patched_e2e = e2e_lane.replace(e2e_anchor, e2e_replacement, 1)
    boot_anchor = '  sh("xcrun simctl erase #{udid}")\n'
    if boot_anchor not in e2e_lane:
        raise SystemExit("Pinned iOS E2E lane no longer has the expected simulator erase")
    shutdown_anchor = '  sh("xcrun simctl shutdown #{udid} || true")\n'
    if shutdown_anchor not in patched_e2e:
        raise SystemExit("Pinned iOS E2E lane no longer has the expected simulator shutdown")
    # The workflow erases and boots once, before preparation/compilation. Never
    # erase that ready simulator a second time here.
    patched_e2e = patched_e2e.replace(
        "  udid = newest_simulator(model, 'iOS')",
        "  udid = ENV.fetch('IOS_SIMULATOR_UDID')",
        1,
    ).replace(shutdown_anchor, "", 1).replace(boot_anchor, "", 1)
    lane_text = earlier_lanes + lane_marker + patched_e2e
    # A separate build-for-testing avoids the upstream lane's `build test`
    # double compilation and makes Products reusable without DerivedData state.
    lane_text += r'''

desc 'Build the pinned EOAI onboarding journey without running or onboarding it'
lane :eoai_build do
  run_tests(
    project: 'HomeAssistant.xcodeproj',
    scheme: 'Tests-UI',
    configuration: 'Debug',
    derived_data_path: File.join(ENV.fetch('IOS_DIR'), 'eoai-native'),
    build_for_testing: true,
    skip_package_dependencies_resolution: true,
    skip_detect_devices: true,
    cloned_source_packages_path: File.join(ENV.fetch('IOS_DIR'), 'eoai-source-packages'),
    xcargs: 'COMPILER_INDEX_STORE_ENABLE=NO -onlyUsePackageVersionsFromResolvedFile',
    destination: "platform=iOS Simulator,id=#{newest_simulator('iPhone 17', 'iOS')}"
  )
end
'''
    testing_lane.write_text(lane_text, encoding="utf-8")

    assert text.count("openExtendedOpenAIAndEditAgent()") == 2
    assert "Companion app iOS saved title" in text
    assert "-collect-test-diagnostics never" in lane_text
    print(f"Patched {target} and {testing_lane}")


if __name__ == "__main__":
    main()
