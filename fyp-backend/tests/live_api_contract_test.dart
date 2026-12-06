// Real HTTP data contract shared by the browser and Flutter, synthetic QA only.
import 'dart:convert';
import 'dart:io';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import '../../fyp_flutter/lib/services/user_service.dart';

void main() {
  test('Flutter and Web receive the same synthetic student identity from the real API', () async {
    // FYP_CONTRACT_EXPECTED points at a rebuilt scenario's expected profile (Academic Model V2, plan §11.4 step 3); default: the original run.
    final browser=jsonDecode(await File(Platform.environment['FYP_CONTRACT_EXPECTED'] ?? '../fyp-backend/tests/artifacts/isolated-2026-11-10/real-e2e.json').readAsString()) as List;
    final expected=(browser.firstWhere((row)=>row['scenario']=='student real login and data contract')['result']['profile']) as Map;
    final client=http.Client();
    addTearDown(client.close);
    final login=await client.post(Uri.parse('http://127.0.0.1:58003/auth/login'),headers:{'Content-Type':'application/json'},body:jsonEncode({'identifier':'qa-e2e-student@student.school.edu','password':'Synthetic-E2E!123'}));
    expect(login.statusCode,200);
    final token=jsonDecode(login.body)['access_token'];
    final auth={'Authorization':'Bearer $token'};
    final mobileProfile=await UserService.fetchUserProfile(authToken:token,apiBaseUrl:'http://127.0.0.1:58003');
    expect(mobileProfile,isNotNull);
    expect(mobileProfile!['user_id'],expected['user_id']);
    expect(mobileProfile['email'],expected['email']);
    final profile=await client.get(Uri.parse('http://127.0.0.1:58003/students/me/profile'),headers:auth);
    expect(profile.statusCode,200);
    final actual=jsonDecode(profile.body) as Map;
    for(final field in ['id','user_id','student_code','name','email','programme_id','is_face_registered']) {
      expect(actual[field],expected[field],reason:'Web and Flutter must agree on $field');
    }
    final forbidden=await client.get(Uri.parse('http://127.0.0.1:58003/admin/staff'),headers:auth);
    expect(forbidden.statusCode,403,reason:'Mobile client must not bypass the same server role boundary');
    expect((await client.post(Uri.parse('http://127.0.0.1:58003/auth/logout'),headers:auth)).statusCode,200);
    expect((await client.get(Uri.parse('http://127.0.0.1:58003/students/me/profile'),headers:auth)).statusCode,401);
  });
}
