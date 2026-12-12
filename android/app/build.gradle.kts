plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.directadb.companion"
    compileSdk = 35

    defaultConfig {
        applicationId = "io.github.yytw21.directadb"
        minSdk = 26
        targetSdk = 35
        versionCode = 8
        versionName = "0.4.2"
    }

    buildTypes {
        release {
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
