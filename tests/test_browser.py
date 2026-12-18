"""Два независимых контекста Chromium с синтетическим микрофоном и камерой."""

import os
import wave

from playwright.sync_api import Error, expect, sync_playwright

from audio.ai.smoke import IDENTIFIER_PART, synthetic_pcm


def wait_media(page):
    page.wait_for_function(
        """() => {
            const state = window.telemedDiagnostics?.();
            return state && state.decodedVideoFrames >= 3 &&
                state.renderedAudioSamples >= 8000 && state.renderedNonSilentSamples >= 1500;
        }""",
        timeout=12000,
    )
    expect(page.locator("#remote-video")).to_be_visible()


def wait_counter(page, counter, previous):
    page.wait_for_function(
        "([name, before]) => window.telemedDiagnostics()[name] > before",
        arg=[counter, previous],
        timeout=4000,
    )


def test_browser_two_participants_media_controls_and_export(base_url, tmp_path):
    microphone = tmp_path / "synthetic-microphone.wav"
    with wave.open(str(microphone), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(16000)
        file.writeframes(synthetic_pcm())

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"],
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
                f"--use-file-for-fake-audio-capture={microphone}",
            ],
        )
        doctor_context = browser.new_context(permissions=["microphone", "camera"])
        patient_context = browser.new_context(permissions=["microphone", "camera"])
        try:
            doctor, patient = doctor_context.new_page(), patient_context.new_page()
            doctor.goto(base_url, wait_until="domcontentloaded")
            expect(doctor.locator("#create-room")).to_be_enabled()
            doctor.locator("#create-room").click()
            expect(doctor.locator("#call-status")).to_have_attribute("data-state", "ready")
            invite = doctor.locator("#patient-invite").get_attribute("href")
            assert bool(invite)
            try:
                patient.goto(invite, wait_until="domcontentloaded")
            except Error:
                raise AssertionError("Не удалось открыть приглашение пациента") from None
            expect(patient.locator("#call-status")).to_have_attribute("data-state", "ready")
            expect(patient.locator("#face-status")).to_be_hidden()
            fragment_removed = "#" not in patient.url and "token=" not in patient.url
            assert fragment_removed
            doctor.locator("#join-call").click()
            patient.locator("#join-call").click()
            for page in (doctor, patient):
                expect(page.locator("#call-status")).to_have_attribute("data-state", "connected", timeout=15000)
                wait_media(page)

            expect(doctor.locator("#face-status")).to_be_visible()
            expect(patient.locator("#face-status")).to_be_hidden()

            for selector, counter in (("#toggle-mic", "sentAudioFrames"), ("#toggle-camera", "sentVideoFrames")):
                control = doctor.locator(selector)
                expect(control).to_have_attribute("aria-pressed", "true")
                control.click()
                expect(control).to_have_attribute("aria-pressed", "false")
                before = doctor.evaluate("(key) => window.telemedDiagnostics()[key]", counter)
                doctor.wait_for_timeout(500)
                observed = doctor.evaluate("(key) => window.telemedDiagnostics()[key]", counter)
                assert observed == before
                control.click()
                expect(control).to_have_attribute("aria-pressed", "true")
                wait_counter(doctor, counter, before)

            entries = doctor.locator("#transcript-entries .entry-meta")
            for role in ("Врач", "Пациент"):
                expect(entries.filter(has_text=role).first).to_be_visible(timeout=28000)
            doctor.locator("#end-call").click()
            for page in (doctor, patient):
                expect(page.locator("#call-status")).to_have_attribute("data-state", "ended", timeout=25000)
                expect(page.locator("#transcript-status")).to_have_attribute("data-state", "complete", timeout=25000)
                expect(page.locator("#download-transcript")).to_be_enabled()
            with patient.expect_download() as download:
                patient.locator("#download-transcript").click()
            exported = download.value.path().read_text(encoding="utf-8")
            contains_expected_roles = "Врач" in exported and "Пациент" in exported
            mentions_no_fixture_id = not IDENTIFIER_PART.search(exported)
            assert contains_expected_roles
            assert mentions_no_fixture_id
        finally:
            doctor_context.close()
            patient_context.close()
            browser.close()
