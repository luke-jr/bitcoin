#!/usr/bin/env python3
# Copyright (c) 2014-2021 The Bitcoin Core developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Test the RPC HTTP basics."""

from test_framework.test_framework import BitcoinTestFramework
from test_framework.address import ADDRESS_BCRT1_UNSPENDABLE
from test_framework.util import assert_equal, ensure_for, reset_http_connection, str_to_b64str

import http.client
import json
import select
import socket
import urllib.parse

class HTTPBasicsTest (BitcoinTestFramework):
    def set_test_params(self):
        self.num_nodes = 3
        self.supports_cli = False

    def setup_network(self):
        self.setup_nodes()

    def run_test(self):

        #################################################
        # lowlevel check for http persistent connection #
        #################################################
        url = urllib.parse.urlparse(self.nodes[0].url)
        authpair = f'{url.username}:{url.password}'
        headers = {"Authorization": f"Basic {str_to_b64str(authpair)}"}

        conn = http.client.HTTPConnection(url.hostname, url.port)
        conn.connect()
        conn.request('POST', '/', '{"method": "getbestblockhash"}', headers)
        out1 = conn.getresponse().read()
        assert b'"error":null' in out1
        assert conn.sock is not None  #according to http/1.1 connection must still be open!

        #send 2nd request without closing connection
        conn.request('POST', '/', '{"method": "getchaintips"}', headers)
        out1 = conn.getresponse().read()
        assert b'"error":null' in out1  #must also response with a correct json-rpc message
        assert conn.sock is not None  #according to http/1.1 connection must still be open!
        conn.close()

        #same should be if we add keep-alive because this should be the std. behaviour
        headers = {"Authorization": f"Basic {str_to_b64str(authpair)}", "Connection": "keep-alive"}

        conn = http.client.HTTPConnection(url.hostname, url.port)
        conn.connect()
        conn.request('POST', '/', '{"method": "getbestblockhash"}', headers)
        out1 = conn.getresponse().read()
        assert b'"error":null' in out1
        assert conn.sock is not None  #according to http/1.1 connection must still be open!

        #send 2nd request without closing connection
        conn.request('POST', '/', '{"method": "getchaintips"}', headers)
        out1 = conn.getresponse().read()
        assert b'"error":null' in out1  #must also response with a correct json-rpc message
        assert conn.sock is not None  #according to http/1.1 connection must still be open!
        conn.close()

        #now do the same with "Connection: close"
        headers = {"Authorization": f"Basic {str_to_b64str(authpair)}", "Connection":"close"}

        conn = http.client.HTTPConnection(url.hostname, url.port)
        conn.connect()
        conn.request('POST', '/', '{"method": "getbestblockhash"}', headers)
        out1 = conn.getresponse().read()
        assert b'"error":null' in out1
        assert conn.sock is None  #now the connection must be closed after the response

        #node1 (2nd node) is running with disabled keep-alive option
        urlNode1 = urllib.parse.urlparse(self.nodes[1].url)
        authpair = f'{urlNode1.username}:{urlNode1.password}'
        headers = {"Authorization": f"Basic {str_to_b64str(authpair)}"}

        conn = http.client.HTTPConnection(urlNode1.hostname, urlNode1.port)
        conn.connect()
        conn.request('POST', '/', '{"method": "getbestblockhash"}', headers)
        out1 = conn.getresponse().read()
        assert b'"error":null' in out1

        #node2 (third node) is running with standard keep-alive parameters which means keep-alive is on
        urlNode2 = urllib.parse.urlparse(self.nodes[2].url)
        authpair = f'{urlNode2.username}:{urlNode2.password}'
        headers = {"Authorization": f"Basic {str_to_b64str(authpair)}"}

        conn = http.client.HTTPConnection(urlNode2.hostname, urlNode2.port)
        conn.connect()
        conn.request('POST', '/', '{"method": "getbestblockhash"}', headers)
        out1 = conn.getresponse().read()
        assert b'"error":null' in out1
        assert conn.sock is not None  #connection must be closed because bitcoind should use keep-alive by default

        # Check excessive request size
        conn = http.client.HTTPConnection(urlNode2.hostname, urlNode2.port)
        conn.connect()
        conn.request('GET', f'/{"x"*1000}', '', headers)
        out1 = conn.getresponse()
        assert_equal(out1.status, http.client.NOT_FOUND)

        conn = http.client.HTTPConnection(urlNode2.hostname, urlNode2.port)
        conn.connect()
        conn.request('GET', f'/{"x"*10000}', '', headers)
        out1 = conn.getresponse()
        assert_equal(out1.status, http.client.BAD_REQUEST)

        self.log.info("Closed or reset connections do not leave long-polling RPCs running")
        node = self.nodes[0]
        url = urllib.parse.urlparse(node.url)
        authpair = f'{url.username}:{url.password}'
        headers = {"Authorization": f"Basic {str_to_b64str(authpair)}"}
        requests = [
            ("waitfornewblock", []),
            ("waitforblock", ["01" * 32]),
            ("waitforblockheight", [node.getblockcount() + 1]),
            ("getblocktemplate", [{"rules": ["segwit"], "longpollid": True}]),
        ]
        for method, params in requests:
            for reset in (False, True):
                conn = http.client.HTTPConnection(url.hostname, url.port)
                conn.request('POST', '/', json.dumps({"method": method, "params": params}), headers)

                def active():
                    return any(command["method"] == method for command in node.getrpcinfo()["active_commands"])

                self.wait_until(active, timeout=5)
                if reset:
                    reset_http_connection(conn)
                else:
                    conn.close()
                self.wait_until(lambda: not active(), timeout=5)

        self.log.info("A half-closed persistent HTTP/1.1 client receives the interim and final responses")
        height = node.getblockcount() + 1
        conn = http.client.HTTPConnection(url.hostname, url.port)
        conn.request('POST', '/', '{"method": "getbestblockhash"}', headers)
        assert b'"error":null' in conn.getresponse().read()
        conn.request('POST', '/', json.dumps({"method": "waitforblockheight", "params": [height, 5000]}), headers | {"Connection": "close"})
        conn.sock.shutdown(socket.SHUT_WR)

        def active_half_closed():
            return any(command["method"] == "waitforblockheight" for command in node.getrpcinfo()["active_commands"])

        self.wait_until(active_half_closed, timeout=1)
        ensure_for(duration=0.2, f=active_half_closed)
        probe = b"HTTP/1.1 100 Continue\r\n\r\n"
        assert select.select([conn.sock], [], [], 5)[0]
        self.wait_until(lambda: conn.sock.recv(len(probe), socket.MSG_PEEK) == probe, timeout=5)
        self.generatetoaddress(node, 1, ADDRESS_BCRT1_UNSPENDABLE, sync_fun=self.no_op)
        response = json.loads(conn.getresponse().read())
        assert_equal(response["result"]["height"], height)
        conn.close()

        self.log.info("A half-closed HTTP/1.0 client receives a final response without an interim response")
        height = node.getblockcount() + 1
        conn = http.client.HTTPConnection(url.hostname, url.port)
        conn._http_vsn = 10
        conn._http_vsn_str = "HTTP/1.0"
        conn.request('POST', '/', json.dumps({"method": "waitforblockheight", "params": [height, 5000]}), headers)
        conn.sock.shutdown(socket.SHUT_WR)
        self.wait_until(active_half_closed, timeout=1)
        assert not select.select([conn.sock], [], [], 0.3)[0]
        self.generatetoaddress(node, 1, ADDRESS_BCRT1_UNSPENDABLE, sync_fun=self.no_op)
        response = json.loads(conn.getresponse().read())
        assert_equal(response["result"]["height"], height)
        conn.close()


if __name__ == '__main__':
    HTTPBasicsTest(__file__).main()
