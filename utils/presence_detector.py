import logging
import threading
import time

_GPIO_IMPORT_ERROR = None
try:
    import RPi.GPIO as _DEFAULT_GPIO
except Exception as _gpio_err:
    _DEFAULT_GPIO = None
    _GPIO_IMPORT_ERROR = str(_gpio_err)

logger = logging.getLogger("pimmich.presence_detector")

VALID_SENSOR_TYPES = ("grove_ultrasonic", "hcsr04", "pir")
MIN_VALID_DISTANCE_CM = 2.0
MAX_VALID_DISTANCE_CM = 400.0
DEFAULT_ECHO_TIMEOUT_S = 0.04
SPEED_OF_SOUND_CM_PER_S = 34300.0


def _measure_ultrasonic_distance(gpio, trig_pin, echo_pin, single_pin=False, timeout_s=DEFAULT_ECHO_TIMEOUT_S):
    """
    Mesure la distance en centimètres via un capteur à ultrasons.
    - single_pin=True  : Grove Ultrasonic Ranger (broche SIG partagée TRIG/ECHO)
    - single_pin=False : HC-SR04 (broches TRIG et ECHO séparées)
    Retourne une distance en cm (float) ou None en cas de timeout / valeur hors plage.
    """
    if single_pin:
        gpio.setup(trig_pin, gpio.OUT)

    gpio.output(trig_pin, gpio.LOW)
    time.sleep(0.000002)
    gpio.output(trig_pin, gpio.HIGH)
    time.sleep(0.00001)
    gpio.output(trig_pin, gpio.LOW)

    if single_pin:
        gpio.setup(trig_pin, gpio.IN, pull_up_down=gpio.PUD_DOWN)

    pulse_start = time.perf_counter()
    deadline = pulse_start + timeout_s
    while gpio.input(echo_pin) == 0:
        pulse_start = time.perf_counter()
        if pulse_start > deadline:
            return None

    pulse_end = pulse_start
    deadline = pulse_start + timeout_s
    while gpio.input(echo_pin) == 1:
        pulse_end = time.perf_counter()
        if pulse_end > deadline:
            return None

    distance_cm = ((pulse_end - pulse_start) * SPEED_OF_SOUND_CM_PER_S) / 2.0
    if distance_cm < MIN_VALID_DISTANCE_CM or distance_cm > MAX_VALID_DISTANCE_CM:
        return None
    return round(distance_cm, 1)


class PresenceMonitor:
    """
    Surveille un capteur de présence branché sur le GPIO du Raspberry Pi
    et décide quand réveiller ou mettre en veille l'écran.

    Capteurs supportés :
    - 'grove_ultrasonic' : Grove Ultrasonic Ranger (1 broche SIG)
    - 'hcsr04'           : HC-SR04 (2 broches TRIG + ECHO)
    - 'pir'              : PIR / Radar à sortie numérique active à HIGH (1 broche OUT)
    """

    def __init__(self, gpio_module=None, required_hits=2, time_func=time.monotonic):
        self._gpio = gpio_module if gpio_module is not None else _DEFAULT_GPIO
        self._required_hits = max(1, int(required_hits))
        self._time = time_func
        self._lock = threading.Lock()

        self._configured_signature = None
        self._configured_pins = []

        self._consecutive_hits = 0
        self._last_presence_ts = None
        self._is_screen_awake = None
        self._is_detected = False
        self._last_distance_cm = None
        self._last_error = None
        self._last_sensor_type = "grove_ultrasonic"
        self._last_enabled = False
        self._last_timeout_seconds = 120

    @property
    def gpio_available(self):
        return self._gpio is not None

    def _cleanup_pins_locked(self):
        if self._gpio is None or not self._configured_pins:
            self._configured_pins = []
            self._configured_signature = None
            return
        try:
            self._gpio.cleanup(self._configured_pins)
        except Exception as e:
            logger.debug(f"Nettoyage GPIO présence ignoré : {e}")
        finally:
            self._configured_pins = []
            self._configured_signature = None

    def cleanup(self):
        """Libère uniquement les broches GPIO utilisées par le détecteur de présence."""
        with self._lock:
            self._cleanup_pins_locked()

    def _ensure_configured_locked(self, sensor_type, pin, echo_pin):
        if self._gpio is None:
            if _GPIO_IMPORT_ERROR:
                return False, f"RPi.GPIO non disponible ({_GPIO_IMPORT_ERROR})."
            return False, "RPi.GPIO non disponible sur ce système."

        if sensor_type not in VALID_SENSOR_TYPES:
            return False, f"Type de capteur inconnu : {sensor_type}"

        if pin <= 0:
            return False, "Numéro de broche GPIO invalide."

        if sensor_type == "hcsr04" and (echo_pin <= 0 or echo_pin == pin):
            return False, "Broche ECHO invalide pour HC-SR04."

        signature = (sensor_type, pin, echo_pin if sensor_type == "hcsr04" else None)
        if self._configured_signature == signature:
            return True, None

        self._cleanup_pins_locked()

        try:
            if hasattr(self._gpio, "setwarnings"):
                self._gpio.setwarnings(False)
            if hasattr(self._gpio, "getmode") and self._gpio.getmode() is None:
                self._gpio.setmode(self._gpio.BCM)

            if sensor_type == "grove_ultrasonic":
                self._gpio.setup(pin, self._gpio.OUT)
                self._gpio.output(pin, self._gpio.LOW)
                self._configured_pins = [pin]
            elif sensor_type == "hcsr04":
                self._gpio.setup(pin, self._gpio.OUT)
                self._gpio.output(pin, self._gpio.LOW)
                self._gpio.setup(echo_pin, self._gpio.IN, pull_up_down=self._gpio.PUD_DOWN)
                self._configured_pins = [pin, echo_pin]
            else:  # pir / digital OUT
                self._gpio.setup(pin, self._gpio.IN, pull_up_down=self._gpio.PUD_DOWN)
                self._configured_pins = [pin]

            self._configured_signature = signature
            self._consecutive_hits = 0
            return True, None
        except Exception as e:
            self._cleanup_pins_locked()
            return False, f"Erreur d'initialisation GPIO : {e}"

    def _read_sensor_locked(self, sensor_type, pin, echo_pin, distance_threshold_cm):
        try:
            if sensor_type == "grove_ultrasonic":
                distance = _measure_ultrasonic_distance(self._gpio, pin, pin, single_pin=True)
                detected = distance is not None and distance <= distance_threshold_cm
                return detected, distance, None
            elif sensor_type == "hcsr04":
                distance = _measure_ultrasonic_distance(self._gpio, pin, echo_pin, single_pin=False)
                detected = distance is not None and distance <= distance_threshold_cm
                return detected, distance, None
            else:  # pir / digital OUT
                detected = bool(self._gpio.input(pin))
                return detected, None, None
        except Exception as e:
            return False, None, f"Erreur de lecture capteur : {e}"

    def evaluate(self, config, in_schedule, manual_override=None, raw_detected=None, distance_cm=None, error=None):
        """
        Évalue la configuration et l'état du capteur, puis retourne l'action souhaitée :
        - 'wake'  : réveiller l'écran
        - 'sleep' : mettre l'écran en veille
        - None    : aucun changement

        Les paramètres optionnels raw_detected/distance_cm/error permettent de tester
        la machine à états sans matériel GPIO.
        """
        with self._lock:
            enabled = bool(config.get("presence_enabled", False))
            sensor_type = config.get("presence_sensor_type", "grove_ultrasonic")
            pin = int(config.get("presence_pin", 24) or 0)
            echo_pin = int(config.get("presence_echo_pin", 25) or 0)
            distance_threshold_cm = max(5, int(config.get("presence_distance_cm", 150) or 150))
            timeout_seconds = max(10, int(config.get("presence_timeout_seconds", 120) or 120))
            respect_schedule = bool(config.get("presence_respect_schedule", True))

            self._last_enabled = enabled
            self._last_sensor_type = sensor_type
            self._last_timeout_seconds = timeout_seconds

            if not enabled:
                self._cleanup_pins_locked()
                self._consecutive_hits = 0
                self._is_detected = False
                self._last_distance_cm = None
                self._last_error = None
                self._is_screen_awake = None
                self._last_presence_ts = None
                return None

            if raw_detected is None and error is None:
                ok, cfg_error = self._ensure_configured_locked(sensor_type, pin, echo_pin)
                if not ok:
                    self._last_error = cfg_error
                    self._is_detected = False
                    self._last_distance_cm = None
                    return None
                raw_detected, distance_cm, error = self._read_sensor_locked(
                    sensor_type, pin, echo_pin, distance_threshold_cm
                )

            self._last_distance_cm = distance_cm
            self._last_error = error
            now = self._time()

            # Pour les capteurs numériques (PIR/radar), on réagit dès le front actif.
            # Pour les ultrasons, on exige required_hits lectures consécutives pour éviter les faux positifs.
            hits_needed = 1 if sensor_type == "pir" else self._required_hits
            if raw_detected:
                self._consecutive_hits += 1
            else:
                self._consecutive_hits = 0

            confirmed_presence = self._consecutive_hits >= hits_needed
            self._is_detected = confirmed_presence

            # Respect des horaires / overrides manuels
            if manual_override == "stop":
                self._consecutive_hits = 0
                return None
            if respect_schedule and not in_schedule and manual_override != "start":
                self._consecutive_hits = 0
                return None

            if confirmed_presence:
                self._last_presence_ts = now
                if self._is_screen_awake is not True:
                    self._is_screen_awake = True
                    return "wake"
                return None

            if self._last_presence_ts is None:
                if self._is_screen_awake is not False:
                    self._is_screen_awake = False
                    return "sleep"
                return None

            elapsed = now - self._last_presence_ts
            if elapsed >= timeout_seconds and self._is_screen_awake is not False:
                self._is_screen_awake = False
                return "sleep"

            return None

    def get_status(self):
        """Retourne l'état courant du détecteur de présence pour l'API web."""
        with self._lock:
            remaining = 0
            if self._last_enabled and self._is_screen_awake and self._last_presence_ts is not None:
                elapsed = self._time() - self._last_presence_ts
                remaining = max(0, int(round(self._last_timeout_seconds - elapsed)))
            return {
                "enabled": self._last_enabled,
                "sensor_available": self.gpio_available,
                "sensor_type": self._last_sensor_type,
                "last_distance_cm": self._last_distance_cm,
                "is_detected": self._is_detected,
                "is_screen_awake": self._is_screen_awake,
                "remaining_seconds": remaining,
                "last_error": self._last_error,
            }
