import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// 正式签名密钥保存在项目之外，绝不提交；没有密钥时仍可构建 debug 包
val signingFile = file(System.getenv("DIRECTADB_SIGNING") ?: "${System.getProperty("user.home")}/.directadb-signing/keystore.properties")
val signingProps = Properties().apply { if (signingFile.isFile) signingFile.inputStream().use { load(it) } }

android {
    namespace = "com.directadb.companion"
    compileSdk = 35

    defaultConfig {
        applicationId = "io.github.yytw21.directadb"
        minSdk = 26
        targetSdk = 35
        versionCode = 12
        versionName = "0.4.5"
    }

    signingConfigs {
        if (signingFile.isFile) {
            create("release") {
                storeFile = file(signingProps.getProperty("storeFile"))
                storePassword = signingProps.getProperty("storePassword")
                keyAlias = signingProps.getProperty("keyAlias")
                keyPassword = signingProps.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            signingConfig = signingConfigs.findByName("release")
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    // 零第三方臃肿依赖，安装包 < 1MB，启动极速
}
