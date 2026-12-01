import os
import unittest
from unittest.mock import Mock, patch

from requests import Request, Response

from wyzecam import api
from wyzecam.api_models import WyzeCamera, WyzeCredential
from wyzecam.tutk import tutk_protocol as protocol


class ProtocolTests(unittest.TestCase):
    def test_binary_frame(self):
        payload = b"\x00\xff\x80"
        frame = bytes.fromhex("484c 0500 3412 03000000 0000 00000000") + payload
        self.assertEqual(protocol.encode(0x1234, payload), frame)
        header, decoded = protocol.decode(frame)
        self.assertEqual((header.protocol, header.code, header.txt_len), (5, 0x1234, 3))
        self.assertEqual(decoded, payload)

    def test_empty_request_and_camera_time_response(self):
        command = protocol.K10090GetCameraTime()
        header, payload = protocol.decode(command.encode())
        self.assertEqual(header.code, 10090)
        self.assertIsNone(payload)
        self.assertEqual(command.expected_response_code, 10091)
        self.assertEqual(command.parse_response(b"\x78\x56\x34\x12"), 0x12345678)

    def test_set_bitrate_command(self):
        header, payload = protocol.decode(protocol.K10052SetBitrate(512).encode())
        self.assertEqual(header.code, 10052)
        self.assertEqual(payload, b"\x00\x02\x00\x00\x00\x00")

    def test_rejects_malformed_frames(self):
        frame = bytes.fromhex("484c 0500 3412 01000000 0000 00000000 ff")
        for reason, invalid in {
            "short header": frame[:15],
            "wrong prefix": b"LH" + frame[2:],
            "missing payload": frame[:-1],
            "trailing byte": frame + b"\x00",
        }.items():
            with self.subTest(reason=reason), self.assertRaises(protocol.TutkWyzeProtocolError):
                protocol.decode(invalid)


class CameraModelTests(unittest.TestCase):
    def setUp(self):
        self.camera = WyzeCamera(
            mac="00112233ABCD", product_model="WYZE_CAKP2JFUS", nickname=" Front Yard! ",
            firmware_ver=None, p2p_id=None, p2p_type=None, ip=None, enr=None,
            timezone_name=None, dtls=None, parent_dtls=None, parent_enr=None,
            parent_mac=None, thumbnail=None,
        )

    def test_name_uri(self):
        with patch.dict(os.environ, URI_SEPARATOR="/", URI_MAC="false"):
            self.assertEqual(self.camera.name_uri, "front-yard")
        with patch.dict(os.environ, URI_SEPARATOR="_", URI_MAC="TRUE"):
            self.assertEqual(self.camera.name_uri, "front_yard_ABCD")
        self.camera.nickname = None
        with patch.dict(os.environ, URI_MAC="false"):
            self.assertEqual(self.camera.name_uri, "00112233abcd")

    def test_substream_firmware(self):
        for version, supported in [(None, False), ("4.36.9", False), ("4.36.10", True),
                                   ("4.36.11", True), ("4.61.1", False)]:
            with self.subTest(version=version):
                self.camera.firmware_ver = version
                self.assertEqual(self.camera.can_substream, supported)


class ApiTests(unittest.TestCase):
    @staticmethod
    def response(body, **headers):
        response = Mock(spec=Response, headers=headers)
        response.json.return_value = body
        response.request = Request("POST", "https://example.invalid/device").prepare()
        return response

    @patch.object(api, "post")
    def test_login(self, post):
        post.return_value = self.response({"access_token": "test-token"})
        credential = api.login(" user@example.invalid ", "md5:test-hash", "key", "id", "phone")
        self.assertIsInstance(credential, WyzeCredential)
        self.assertEqual((credential.access_token, credential.phone_id), ("test-token", "phone"))
        post.assert_called_once()
        self.assertEqual(post.call_args.args, (f"{api.AUTH_API}/api/user/login",))
        params = post.call_args.kwargs
        self.assertEqual(params["json"], {"email": "user@example.invalid", "password": "test-hash"})
        self.assertEqual((params["headers"]["apikey"], params["headers"]["keyid"]), ("key", "id"))

    @patch.object(api, "post")
    def test_camera_list_filters_and_maps_devices(self, post):
        device = {
            "product_type": "Camera", "mac": "1234", "product_model": "HL_CAM4",
            "device_params": {"p2p_id": "peer", "camera_thumbnails": {"thumbnails_url": "image"}},
        }
        devices = [{"product_type": "Plug"}, dict(device, mac=""), dict(device, product_model=""), device]
        post.return_value = self.response({"code": "1", "data": {"device_list": devices}})
        camera, = api.get_camera_list(WyzeCredential(access_token="token", phone_id="phone"))
        self.assertIsInstance(camera, WyzeCamera)
        self.assertEqual((camera.mac, camera.model_name, camera.p2p_id, camera.thumbnail),
                         ("1234", "V4", "peer", "image"))
        self.assertEqual(post.call_args.kwargs["json"]["access_token"], "token")

    def test_response_errors(self):
        with self.assertRaises(api.AccessTokenError):
            api.validate_resp(self.response({"code": 2001}))
        with self.assertRaises(api.WyzeAPIError) as error:
            api.validate_resp(self.response({"errorCode": 42, "description": "unavailable"}))
        self.assertEqual((error.exception.code, error.exception.msg), ("42", "unavailable"))

    def test_rate_limit_threshold(self):
        response = self.response({"data": {}}, **{"X-RateLimit-Remaining": "10"})
        with self.assertRaises(api.RateLimitError) as error:
            api.validate_resp(response)
        self.assertEqual(error.exception.remaining, 10)
        response.json.assert_not_called()
        response.headers["X-RateLimit-Remaining"] = "11"
        self.assertEqual(api.validate_resp(response), {})
        response.raise_for_status.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
