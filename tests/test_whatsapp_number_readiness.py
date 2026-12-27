import unittest
from unittest.mock import Mock
from services.integrations.whatsapp_client import verify_business_phone, WHATSAPP_READ_API_URL

class TestWhatsAppNumberReadiness(unittest.TestCase):
    def test_supported_read_only_endpoint_exact_binding(self):
        get=Mock()
        get.return_value.json.return_value={"id":"12345678","display_phone_number":"+972 55-252-3454"}
        self.assertTrue(verify_business_phone("12345678","synthetic-token","972552523454",get=get))
        get.assert_called_once()
        args,kwargs=get.call_args
        self.assertEqual(args[0],WHATSAPP_READ_API_URL+"/12345678")
        self.assertEqual(kwargs["params"],{"fields":"id,display_phone_number"})
        self.assertFalse(kwargs["allow_redirects"])

    def test_wrong_number_id_or_error_is_blocked(self):
        get=Mock()
        get.return_value.json.return_value={"id":"99999999","display_phone_number":"+972 55-252-3454"}
        self.assertFalse(verify_business_phone("12345678","synthetic-token","972552523454",get=get))
        get.return_value.json.return_value={"id":"12345678","display_phone_number":"+972 50-000-0000"}
        self.assertFalse(verify_business_phone("12345678","synthetic-token","972552523454",get=get))
        get.side_effect=TimeoutError()
        self.assertFalse(verify_business_phone("12345678","synthetic-token","972552523454",get=get))
