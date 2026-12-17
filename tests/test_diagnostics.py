"""Safe request and event-loop diagnostics."""

import unittest
import logging
import sys
from io import BytesIO
from unittest.mock import patch

from app.diagnostics import LineTimestampFormatter, LoopDelayProbe
from app.llm_groups import request_completion


class DiagnosticsTests(unittest.TestCase):
    def test_multiline_messages_and_tracebacks_have_timestamp_on_every_line(self):
        formatter = LineTimestampFormatter()
        try:
            raise ValueError('second line')
        except ValueError:
            exception = sys.exc_info()
        record = logging.LogRecord('atlas.diagnostics', logging.ERROR, __file__, 1,
                                   'first line\nmore detail', (), exception)
        lines = formatter.format(record).splitlines()
        self.assertGreater(len(lines), 3)
        for line in lines:
            self.assertRegex(line, r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} '
                                   r'\[ERROR\] \[atlas-debug\] ')
        self.assertIn('ValueError: second line', lines[-1])

    def test_event_loop_probe_reports_only_material_delay(self):
        probe = LoopDelayProbe(interval_seconds=2)
        probe.last_tick = 100
        with patch('app.diagnostics.logger.warning') as warning:
            self.assertEqual(probe.tick(102.5), 0.5)
            warning.assert_not_called()
            self.assertEqual(probe.tick(107), 2.5)
            warning.assert_called_once()

    def test_http_trace_reports_phases_without_prompt_or_credentials(self):
        events = []
        reply = BytesIO(b'{"choices":[{"message":{"content":"OK"}}]}')
        with patch('app.llm_groups.urlopen', return_value=reply):
            answer = request_completion('https://secret@example.com/v1', 'model', 'secret-key',
                                        [{'role': 'user', 'content': 'private sample'}], 60,
                                        debug=lambda level, message: events.append((level, message)))
        self.assertEqual(answer, 'OK')
        text = ' '.join(message for _, message in events)
        self.assertIn('HTTP 请求开始', text)
        self.assertIn('HTTP 响应头已到达', text)
        self.assertIn('HTTP 响应体读取完成', text)
        self.assertNotIn('private sample', text)
        self.assertNotIn('secret-key', text)
        self.assertNotIn('secret@', text)


if __name__ == '__main__':
    unittest.main()
